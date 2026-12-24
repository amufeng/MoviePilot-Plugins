# -*- coding: utf-8 -*-
"""Adult cover pipeline: DMM official poster -> MGStage
portrait -> DMM jacket -> AVE bigcover -> JavDB covers -> borrowed
jacket / actor photo, proportion-first jacket cropping, the
shared actor-avatar pool and verified image writes
(split from adult_mixin in v0.9.75 — pure code
motion).
"""
import hashlib
import os
import re
import time
import shutil
import subprocess
import tempfile
from .adult import (ADULT_VIDEO_EXTS, atomic_write_bytes,
                    frame_candidate_timestamps)
from .common import logger
from .facedetect import detect_faces
from .javrate import cover_url_candidates
from .metadata import (CoverFetchError, ave_bigcover_urls,
                       build_poster_detail,
                       dmm_cid_candidates, dmm_image_url,
                       jacket_acceptable, jacket_layout,
                       mgstage_poster_urls, portrait_acceptable,
                       poster_spine_veto, proportion_family,
                       proportion_spine_confirmed, safe_fetch_cover)
from .safety import SafetyError, validate_path, verify_written_file


def _proportion_cover_box(rgb):
    """Peel only near-uniform strips continuous with their edge colour.

    These are conservative border tolerances, not jacket/spine priors.
    A solid image, or an edge without a measurable transition, proves
    no frame at all and keeps the full image.
    """
    import numpy as np

    height, width = rgb.shape[:2]
    full = (0, 0, width, height)

    def strip_count(lines):
        seed = lines[0].mean(axis=0)
        count = 0
        for line in lines:
            if np.max(line.std(axis=0)) > 2.0 \
                    or np.max(np.abs(line.mean(axis=0) - seed)) > 4.0:
                break
            count += 1
        return count

    top = strip_count(rgb)
    if top == height:
        return full
    bottom = height - strip_count(rgb[top:][::-1])
    if top >= bottom:
        return full
    middle = rgb[top:bottom].transpose(1, 0, 2)
    left = strip_count(middle)
    if left == width:
        return full
    right = width - strip_count(middle[left:][::-1])
    if left >= right or top >= bottom:
        return full
    return left, top, right, bottom


def _proportion_black_edge(gray):
    """RT64 R8: a column is trimmable only if it is a band in ALL THREE
    vertical thirds AND the brightness is still rising ahead (a shadow
    ramp); a flat dark design strip is not a shadow and must not be
    cut. The first three columns from the scanned edge are exempt
    from the ramp test (the shadow's flat bottom).

    SSIS-500's 421-442 strip is flat dark design (means 31-43) with a
    crease highlight at 437-438; v3 ate all 22px of it and stopped on
    the crease at 443. EBWH-085's 421-432 is a genuine ramp (79 -> 141).
    A ramp rises; a design strip is flat. Return the leading trim
    count, including at most two bright lip columns before a black
    run. A non-black column after the run stops it immediately. The
    caller recomputes this on the left-trimmed window before
    inspecting its right edge; the right edge is the same function on
    the reversed window, so the ramp mirrors automatically.
    """
    import numpy as np

    height, width = gray.shape
    limit = int(width * 0.08)
    if limit <= 0:
        return 0
    means = gray.mean(axis=0)

    def _third_band(rows):
        if rows.size == 0:
            return None
        t_means = rows.mean(axis=0)
        t_median = float(np.median(t_means[width // 4:3 * width // 4]))
        return (t_means < t_median * 0.55) & ((rows > 150).mean(axis=0) < 0.05)

    thirds = [gray[:height // 3], gray[height // 3:2 * height // 3],
              gray[2 * height // 3:]]
    masks = [_third_band(t) for t in thirds]
    masks = [m for m in masks if m is not None]
    if masks:
        black = masks[0].copy()
        for mask in masks[1:]:
            black &= mask
    else:
        median = float(np.median(means[width // 4:3 * width // 4]))
        black = (means < median * 0.55) & ((gray > 150).mean(axis=0) < 0.05)
    ok = np.zeros(width, dtype=bool)
    for i in range(width):
        if not black[i]:
            continue
        if i < 3 or (i + 2 < width and means[i + 2] > means[i] + 2.0):
            ok[i] = True
    start = 0
    while start < min(2, limit) and not ok[start]:
        start += 1
    if start >= limit or not ok[start]:
        return 0
    end = start
    while end < limit and ok[end]:
        end += 1
    return end

class AdultCoverMixin:
    def _fetch_cover(self, url, proxies=None):
        """safe_fetch_cover with the transport chosen by route: the
        direct path pins the connection to the DNS answer the SSRF
        check validated (review 2026-11-30 J-3); the proxied path
        resolves at the (trusted) proxy and cannot pin."""
        try:
            return safe_fetch_cover(
                url, self._jdb_request, proxies=proxies,
                transport=None if proxies else "pinned")
        except CoverFetchError as exc:
            if exc.status is not None:
                raise
            # Network-class failure (no HTTP answer): one retry on
            # the same route. A single transient failure used to
            # degrade the poster for the whole scrape — the AVE
            # jacket for SMBD-115/LAFBD-41 on 2026-12-14 — while
            # an origin 404 or a gate reject is a definitive
            # answer and never retries.
            return safe_fetch_cover(
                url, self._jdb_request, proxies=proxies,
                transport=None if proxies else "pinned")

    def _adult_fetch_cover(self, url):
        """Download only recognizable image content; never persist HTML as a poster."""
        if not self._side_effects_allowed():
            raise RuntimeError("安全状态下不写入封面")
        try:
            return self._fetch_cover(url, proxies=self._jdb_proxies())
        except CoverFetchError as exc:
            # Cover transport failures are not failures of the JavDB
            # metadata account and must not feed its circuit breaker.
            logger.warning(
                f"浣熊 封面下载失败诊断: {exc} "
                f"status={getattr(exc, 'status', None)}")
            raise CoverFetchError(
                str(exc), status=getattr(exc, "status", None)) from exc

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

    def _note_route(self, route, result, data=None, **detail):
        """Record one source-chain outcome (RT18 gates 1/4): every
        official-poster route the pipeline tries leaves a line in
        ``self._cover_chain`` — ok / http_404 / gate_reject /
        no_cid / no_url / error, with the fetched size when bytes
        came back — so the entry meta can later prove the crop
        branch was reached only after each official route was
        positively tried and found unavailable. Proportion attempts also
        attach their family, confirmation and trim geometry here.
        """
        chain = getattr(self, "_cover_chain", None)
        if chain is None:
            return
        entry = {"route": route, "result": result}
        if data is not None:
            try:
                import io

                from PIL import Image
                with Image.open(io.BytesIO(data)) as image:
                    entry["size"] = list(image.size)
            except Exception:
                pass
        entry.update(detail)
        chain.append(entry)
        # The chain used to live only in the entry meta, so a
        # failed fetch left no trace in the log and a transient
        # network failure was indistinguishable from a missing
        # image (SMBD-115/LAFBD-41 AVE, 2026-12-14). Log every
        # route outcome as it happens.
        logger.info(
            f"浣熊 封面来源 {route}: {result}"
            + (f" size={entry['size']}" if "size" in entry else ""))

    def _adult_proportion_poster(self, data):
        """RT63 jacket v3, or an abstention for the untouched legacy chain.

        Geometry is always relative to the established jacket box. The
        gradient only confirms the predicted spine neighbourhood; its
        peak NEVER positions the window. Imports stay optional/lazy, as
        in facedetect; missing dependencies cannot break legacy crops.
        """
        detail = {"source_size": None, "box": None, "family": None,
                  "ratio": None, "confirmation": None, "window": None,
                  "crop_box": None, "trim": None, "black_trim": None,
                  "reason": "error"}
        try:
            import io

            import numpy as np
            from PIL import Image

            with Image.open(io.BytesIO(data)) as image:
                width, height = image.size
                detail["source_size"] = [width, height]
                if width * height > 50_000_000 or width < 3 or height < 1:
                    return None, detail
                image.load()
                rgb = image.convert("RGB")
                box = _proportion_cover_box(np.asarray(rgb, dtype=np.float32))
                detail["box"] = list(box)
                bx, by, right, bottom = box
                bw, bh = right - bx, bottom - by
                ratio = bw / bh
                detail["ratio"] = ratio
                family = proportion_family(ratio)
                if family is None:
                    detail["reason"] = "ratio_reject"
                    return None, detail
                detail["family"] = family

                gray = np.asarray(rgb.crop(box).convert("L"), dtype=np.float32)
                gradient = np.abs(np.diff(gray, axis=1)).mean(axis=0)
                gradient = np.convolve(gradient, np.ones(3) / 3, mode="same")
                margin = int(bw * 0.04)
                interior = gradient[margin:len(gradient) - margin]
                global_max = float(interior.max()) if interior.size else 0.0
                predicted = int(bw * 0.524)
                radius = int(bw * 0.03)
                nearby = gradient[max(margin, predicted - radius):
                                  min(len(gradient) - margin,
                                      predicted + radius + 1)]
                confidence = (float(nearby.max()) / global_max
                              if global_max > 0 and nearby.size else 0.0)
                detail["confirmation"] = confidence
                if not proportion_spine_confirmed(ratio, confidence):
                    detail["reason"] = "spine_reject"
                    return None, detail

                # Safety inset is part of the reported total left trim,
                # not another deduction on top of the measured L values.
                left = predicted + 2
                window = gray[:, left:]
                trim_left = _proportion_black_edge(window)
                window = window[:, trim_left:]
                trim_right = _proportion_black_edge(window[:, ::-1])
                x0, x1 = bx + left + trim_left, right - trim_right
                crop_box = (x0, by, x1, bottom)
                detail.update(window=[x0, x1], crop_box=list(crop_box),
                              trim=[2 + trim_left, trim_right],
                              black_trim=[trim_left, trim_right])
                poster = image.crop(crop_box)
                out = io.BytesIO()
                options = {}
                if image.info.get("icc_profile"):
                    options["icc_profile"] = image.info["icc_profile"]
                if image.format == "JPEG":
                    from PIL import JpegImagePlugin

                    options["quality"] = 88
                    options["subsampling"] = JpegImagePlugin.get_sampling(image)
                # Keep the source format, encode the crop once, then write
                # these bytes directly. No resize, enhancement or re-check.
                poster.save(out, format=image.format, **options)
                detail["reason"] = "ok"
                return out.getvalue(), detail
        except Exception as exc:
            detail["reason"] = "error"
            detail["error"] = str(exc)
            return None, detail

    def _adult_dmm_image(self, code, kind):
        """Fetch a ready-made DMM image for a catalogue number.

        kind "ps" is the official portrait poster, "pl" the full
        jacket at high resolution. Returns validated image bytes or
        None — every failure (no cid for this code form, host
        unreachable, placeholder-sized poster) simply means the
        caller falls back to cropping the JavDB cover. The padded
        cid is tried first, then the depadded variant. When the
        caller sets ``self._route_label`` first, the outcome is
        recorded on the cover chain under that label (RT18
        gate 1) — a label attribute, not a parameter, so the
        call signature the pipeline has always used is unchanged.
        """
        route = getattr(self, "_route_label", None)
        self._route_label = None
        cids = dmm_cid_candidates(code)
        if not cids:
            if route:
                self._note_route(route, "no_cid")
            return None
        gate = portrait_acceptable if kind == "ps" else jacket_acceptable
        outcome = "error"
        rejected = None
        for candidate in cids:
            url = dmm_image_url(candidate, kind)
            for proxies in (self._dmm_proxies(), None):
                try:
                    data = self._fetch_cover(url, proxies=proxies)
                except CoverFetchError as exc:
                    if exc.status == 404:
                        outcome = "http_404"
                        break  # the origin's own 404: this cid does not
                        # exist — the other route would only re-ask it
                    continue
                except Exception:
                    continue
                if gate(data):
                    if route:
                        self._note_route(route, "ok", data)
                    return data
                outcome = "gate_reject"
                rejected = data
                break  # fetched but failed the gate — no proxy retry
        if route:
            self._note_route(route, outcome, rejected)
        return None

    def _adult_mgs_image(self, code):
        """Fetch the MGStage official portrait poster (RT18 gate 1).

        Some labels' catalogues live on MGStage, not FANZA — the
        SIRO line is the measured case (RT17): every DMM cid form
        404s there, while image.mgstage.com serves the official
        portrait at 479x600. The URL is a pure function of the
        number for the labels metadata.mgstage_poster_urls maps;
        anything else simply falls through. Same size gate and
        route discipline as the DMM ps fetch; the outcome is
        recorded as route "mgs".
        """
        urls = mgstage_poster_urls(code)
        if not urls:
            self._note_route("mgs", "no_url")
            return None
        outcome = "error"
        rejected = None
        for url in urls:
            for proxies in (self._dmm_proxies(), None):
                try:
                    data = self._fetch_cover(url, proxies=proxies)
                except CoverFetchError as exc:
                    if exc.status == 404:
                        outcome = "http_404"
                        break
                    continue
                except Exception:
                    continue
                if portrait_acceptable(data):
                    self._note_route("mgs", "ok", data)
                    return data
                outcome = "gate_reject"
                rejected = data
                break
        self._note_route("mgs", outcome, rejected)
        return None

    def _adult_ave_jacket(self, code):
        """Fetch the AVEntertainments bigcover jacket for a number.

        Second only to DMM in the poster chain (feng's ranking,
        2026-11-29): AVEntertainments retails the uncensored export
        lines FANZA never carried, so for those older titles this is
        the only full jacket that exists. The URL is a pure function
        of the number, no catalogue lookup needed. Returns validated
        jacket bytes or None — a 404 or an undersized image simply
        falls through to the next source. Records its outcome on
        the cover chain when the caller set ``self._route_label``
        (RT18 gate 1), like _adult_dmm_image.
        """
        route = getattr(self, "_route_label", None)
        self._route_label = None
        urls = ave_bigcover_urls(code)
        if not urls:
            if route:
                self._note_route(route, "no_url")
            return None
        outcome = "error"
        rejected = None
        for url in urls:
            for proxies in (self._dmm_proxies(), None):
                try:
                    data = self._fetch_cover(url, proxies=proxies)
                except CoverFetchError as exc:
                    if exc.status == 404:
                        outcome = "http_404"
                        break  # the origin's own 404 for this host —
                        # re-asking it over the other route cannot help
                    continue
                except Exception:
                    continue
                if jacket_acceptable(data):
                    if route:
                        self._note_route(route, "ok", data)
                    return data
                outcome = "gate_reject"
                rejected = data
                break  # fetched but failed the gate — no proxy retry
        if route:
            self._note_route(route, outcome, rejected)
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

    def _adult_alias_profile_images(self, lib_dir, stem):
        """Expose the images of one video stem under the names the
        active media-server profile discovers.

        Emby (verified against a live Emby 4.10.2, 2026-12-02):
        - ``<stem>-poster.jpg`` is natively read as the Primary image;
          ``poster.jpg`` / ``folder.jpg`` are folder-level fallbacks.
        - ``<stem>.jpg`` — the Feiniu BACKDROP name — is read by Emby
          as the same-name PRIMARY image and outranks ``-poster``, so
          with it present the landscape jacket wins the poster slot.
        - ``<stem>-fanart.jpg`` is read as a Backdrop.
        So the jacket is additionally exposed as ``<stem>-fanart.jpg``
        and the Feiniu-named ``<stem>.jpg`` is renamed away (it is a
        hard link, so nothing is lost) because Feiniu is not reading
        this tree. ``poster.jpg`` and ``folder.jpg`` both carry the
        portrait poster.

        UGREEN （绿联影视， official UGOS Pro docs, beta 2026-12-17):
        ``poster.jpg`` is the cover; the background name differs
        between doc versions (``fanart.jpg`` for movies,
        ``background.jpg`` for series), so both are written. A
        same-name image is a cover candidate there too, so the
        Feiniu ``<stem>.jpg`` jacket is renamed away exactly as
        under Emby. No ``folder.jpg`` / ``backdrop.jpg`` — Emby
        names UGREEN never documents.

        Feiniu: the jacket belongs at ``<stem>.jpg``; when a
        profile switch back finds it renamed away, it is restored
        as a hard link from whichever alias still carries it.

        Sources are resolved across every profile's names, so a
        folder landed under one profile can be re-aliased under
        another without re-scraping (the migration path). Hard
        links, so no extra disk; existing alias files are replaced
        so a re-scrape supersedes stale art. Only the first stem
        of a multi-video title should be passed."""
        from .mediaprofile import PROFILE_EMBY, PROFILE_FEINIU, \
            PROFILE_UGREEN
        profile = getattr(self, "_media_profile", "feiniu")
        # ``stem`` may be absolute or a bare basename; resolve against
        # lib_dir so the sources are found either way.
        stem_base = os.path.basename(str(stem).rstrip("/\\"))
        poster = os.path.join(lib_dir, stem_base + "-poster.jpg")
        jacket = os.path.join(lib_dir, stem_base + ".jpg")
        fanart = os.path.join(lib_dir, stem_base + "-fanart.jpg")

        def _first_existing(candidates):
            for candidate in candidates:
                if os.path.lexists(candidate):
                    return candidate
            return None

        def _link(source, target):
            if os.path.normpath(source) == os.path.normpath(target):
                return
            source_stat = os.lstat(source)
            validate_path(target, self._adult_library_root,
                          include_root=False)
            if os.path.lexists(target):
                os.unlink(target)
            os.link(source, target)
            verify_written_file(
                target, self._adult_library_root,
                (source_stat.st_dev, source_stat.st_ino))

        poster_source = _first_existing((
            poster,
            os.path.join(lib_dir, "poster.jpg"),
            os.path.join(lib_dir, "folder.jpg")))
        jacket_source = _first_existing((
            jacket, fanart,
            os.path.join(lib_dir, "backdrop.jpg"),
            os.path.join(lib_dir, "fanart.jpg"),
            os.path.join(lib_dir, "background.jpg")))
        if profile == PROFILE_FEINIU:
            if jacket_source and not os.path.lexists(jacket):
                _link(jacket_source, jacket)
            return
        if poster_source:
            _link(poster_source, os.path.join(lib_dir, "poster.jpg"))
            if profile == PROFILE_EMBY:
                _link(poster_source,
                      os.path.join(lib_dir, "folder.jpg"))
        if jacket_source:
            if profile == PROFILE_EMBY:
                _link(jacket_source,
                      os.path.join(lib_dir, "backdrop.jpg"))
                _link(jacket_source, fanart)
            elif profile == PROFILE_UGREEN:
                _link(jacket_source,
                      os.path.join(lib_dir, "fanart.jpg"))
                _link(jacket_source,
                      os.path.join(lib_dir, "background.jpg"))
            # Feiniu is not reading this tree: drop the same-name
            # jacket that would otherwise take the cover slot.
            if os.path.lexists(jacket):
                os.unlink(jacket)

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

    @staticmethod
    def _adult_crop_face_state(data):
        """Return True/False for a usable face result, None when unavailable."""
        faces = detect_faces(data)
        return None if faces is None else bool(faces)

    @staticmethod
    def _adult_image_size(data):
        try:
            import io

            from PIL import Image
            with Image.open(io.BytesIO(data)) as image:
                return list(image.size)
        except Exception:
            return None

    @classmethod
    def _adult_is_landscape(cls, data):
        size = cls._adult_image_size(data)
        return bool(size) and size[0] > size[1] * 1.05

    def _adult_preview_poster(self, previews, code):
        """A poster built from the first preview still that shows
        a detectable face, or None.

        The rescue for seller covers whose face is mosaic-censored
        (the FC2-PPV-5014146 defect, 2026-12-04): YuNet finds no
        face in such a cover — the mosaic destroys the features —
        so the cover alone can never yield a face-guided poster,
        and shipping it puts a pixelated block where the performer
        should be. The title's own preview stills are the next
        candidate set: the first one with a detectable face (a
        face the detector can see is a face that is not mosaic'd)
        is cropped with the same build_poster + post-crop face
        re-check as the main pipeline. Bounded scan; a failed
        download or a faceless still simply moves to the next,
        and so does a still whose crop fails the re-check — it
        is never re-cut with a second window (feng 2026-12-04).
        The returned kind carries a "-preview" suffix so the
        entry's poster_source records where the poster came from.
        """
        for url in list(previews or [])[:6]:
            try:
                data = self._adult_fetch_cover(url)
            except Exception:
                continue
            faces = detect_faces(data)
            if not faces:
                continue
            poster, kind, detail = build_poster_detail(data, code, faces)
            if kind in ("original", "nocrop"):
                continue
            if kind != "asis":
                # Every crop kind is face-checked, not only the
                # face-guided ones: the rescue exists to ship a
                # face-bearing poster, and a panel/centre crop of
                # a still shipped empty scenery unchecked
                # (SMBD-115, 2026-12-14). A still whose crop
                # failed the re-check is not cut a second time
                # (feng 2026-12-04) — the next still gets its
                # turn, and when no still works the caller falls
                # to a frame of the entry's own video.
                if self._adult_crop_face_state(poster) is False:
                    continue
            return poster, kind + "-preview", detail
        return None

    def _adult_place_cover_images(self, stems, cover_url=None, code=None,
                                  previews=None, name=None,
                                  existing_source=None):
        """Place the two cover images for each video stem.

        <stem>-poster.jpg is the portrait poster Feiniu reads;
        <stem>.jpg is the full jacket Feiniu reads as the backdrop,
        and doubles as the archive copy. Under the emby profile
        the folder-level poster.jpg / backdrop.jpg / folder.jpg are
        added as hard links (see _adult_alias_profile_images). Existing
        files are kept; repeated stems hardlink to the first file
        written per kind.

        Ready-made DMM / MGStage portraits keep their existing size
        gates and priority. Jacket candidates (DMM pl, AVE, JavDB) try
        RT63's boxed DVD/BD proportion window first: spine confirmation,
        fixed 0.524 origin, 2px inset, v3 black-edge trim. A proportion
        hit ships as "prop" once any detected face lands inside
        its window (a faceless window on a face-bearing source
        is a false jacket claim and falls to classification).
        Its full source remains the backdrop. An out-of-family box or
        unconfirmed spine runs the complete old crop/re-check chain on
        the original bytes and face results, preserving that fallback.
        AVE legacy crops keep their "ave" / "ave-redo" source tags.

        The legacy face re-check's rebuild (the "-redo" kinds) stops
        at one more boundary (feng 2026-12-04): when the
        rebuild would centre-crop the source — a second cut
        of a non-jacket still/cover, the SIRO-1736 defect — a
        face-bearing frame of the entry's own video replaces
        it (poster_source "frame", poster and backdrop alike)
        whenever one is available. Panel/wrap rebuilds of a
        real jacket are the RT18-gated fixed crop and stand.

        Last resort on the JavDB-cover branch (2026-12-04):
        when the cover shows no detectable face AND the
        preview rescue also yields nothing, a face-bearing
        frame of the entry's own video becomes poster AND
        backdrop (poster_source "frame") — the seller's
        stills are sometimes mosaic-censored at the source
        while the video itself is not (FC2-PPV-5014146). The
        frame engages only when a face is actually found in
        one; a faceless frame never displaces the official
        cover. ``name`` (the entry name) gates the fallback:
        only the code-bearing apply paths pass it, so the
        western line sharing this pipeline keeps its existing
        behaviour.

        The JavDB cover is optional and downloaded lazily. It is used
        as backdrop beside an official portrait, or as the final crop
        candidate; DMM/MGStage can still provide a poster without it.
        A backdrop fetch failure degrades only that image. Existing
        poster files are preserved as a set, and their recorded source
        is kept unless a new poster is actually written.
        """
        self._cover_chain = []
        self._last_cover_detail = None
        cover_bytes = None
        poster_bytes = None
        source = "crop"
        build_detail = None
        backdrop_bytes = None
        if code:
            try:
                self._route_label = "dmm_ps"
                poster_bytes = self._adult_dmm_image(code, "ps")
            except Exception:
                poster_bytes = None
            finally:
                self._route_label = None
            if poster_bytes is not None:
                source = "dmm"
            else:
                try:
                    poster_bytes = self._adult_mgs_image(code)
                except Exception:
                    poster_bytes = None
                if poster_bytes is not None:
                    source = "mgs"
        if poster_bytes is not None:
            if cover_url:
                try:
                    backdrop_bytes = cover_bytes = \
                        self._adult_fetch_cover(cover_url)
                except CoverFetchError as exc:
                    self._note_route(
                        "javdb_backdrop", "error", error=str(exc)[:120])
                    backdrop_bytes = cover_bytes = None
        else:
            # Crop candidates in pipeline order, materialized
            # lazily (RT18 gate 2): a candidate whose jacket
            # layout cannot be positively established (build kind
            # "nocrop") is not cropped at all — the next source
            # gets its turn, and only the last candidate's nocrop
            # degrades to shipping that source untouched. In every
            # non-nocrop case the fetch pattern matches the
            # pre-RT18 pipeline exactly: a source is fetched only
            # when every earlier branch has missed, and the winner
            # is the backdrop.
            def _candidates():
                if code:
                    try:
                        self._route_label = "dmm_pl"
                        hi = self._adult_dmm_image(code, "pl")
                    except Exception:
                        hi = None
                    finally:
                        self._route_label = None
                    if hi is not None:
                        yield "dmm_pl", hi
                    try:
                        self._route_label = "ave"
                        ave = self._adult_ave_jacket(code)
                    except Exception:
                        ave = None
                    finally:
                        self._route_label = None
                    if ave is not None:
                        yield "ave", ave
                if cover_url:
                    try:
                        cover = self._adult_fetch_cover(cover_url)
                    except CoverFetchError as exc:
                        self._note_route(
                            "javdb_cover", "error", error=str(exc)[:120])
                    else:
                        yield "javdb_cover", cover

            winner = None
            for tag, crop_bytes in _candidates():
                faces = detect_faces(crop_bytes)
                if faces is None and self._adult_is_landscape(
                        crop_bytes):
                    # Detector unavailable is "no information",
                    # not "no faces" (092415_159 recurrence,
                    # 2026-12-22: the fnOS-native MoviePilot venv
                    # carries no onnxruntime, so detect_faces
                    # returned None, the proportion face gate
                    # below skipped on the falsy value, and the
                    # faceless right-half crop shipped again).
                    # Every landscape crop kind — prop, panel,
                    # wrap, centre — is face-gated, so with no
                    # detector none of them may ship blind: the
                    # source goes out whole as "original" (a
                    # fallback source, so the poster retry
                    # upgrades it once detection works again).
                    detail = {"source_size": self._adult_image_size(
                        crop_bytes), "window": None,
                        "reason": "detector_unavailable"}
                    self._note_route("crop:" + tag,
                                     "detector_unavailable",
                                     crop_bytes, **detail)
                    winner = (tag, crop_bytes, crop_bytes,
                              "original", detail, faces)
                    break
                poster_try, detail = self._adult_proportion_poster(crop_bytes)
                self._note_route("prop:" + tag, detail["reason"],
                                 crop_bytes, **detail)
                logger.info(
                    f"浣熊 比例裁切 {code or ''} {tag}: "
                    f"{detail['reason']} family={detail.get('family')} "
                    f"ratio={detail.get('ratio')} "
                    f"confirmation={detail.get('confirmation')} "
                    f"trim={detail.get('trim')}")
                if poster_try is not None and faces:
                    # A proportion hit is only a jacket claim: the
                    # spine gradient can false-confirm on a landscape
                    # still (092415_159, 2026-12-16: 884x505 promo
                    # still, ratio on the bluray edge, sofa/text
                    # gradient at the predicted spine, crop shipped
                    # faceless). When the source shows faces, at
                    # least one must land inside the crop window;
                    # otherwise the claim fails and the legacy
                    # classification decides (still/wide covers then
                    # ship whole via horizontal reuse). Faceless
                    # sources keep the proportion crop untouched.
                    win = detail.get("window") or (0, 0)
                    if not any(win[0] <= f[0] + f[2] / 2 <= win[1]
                               for f in faces):
                        detail = dict(detail, reason="face_reject")
                        poster_try = None
                        self._note_route("prop:" + tag, "face_reject",
                                         crop_bytes, **detail)
                if poster_try is not None:
                    kind = "prop"
                else:
                    # An abstention is not a new fallback policy: feed
                    # the original bytes AND faces to the unchanged old
                    # builder, including its original re-check ladder.
                    poster_try, kind, detail = build_poster_detail(
                        crop_bytes, code, faces)
                winner = (tag, crop_bytes, poster_try, kind,
                          detail, faces)
                if kind != "nocrop":
                    break
                self._note_route("crop:" + tag, "nocrop")
            if winner is None:
                preview = self._adult_preview_poster(
                    previews, code) if previews else None
                if preview is not None:
                    poster_bytes, source, build_detail = preview
                    backdrop_bytes = poster_bytes
                    winner = ("preview", poster_bytes, poster_bytes,
                              source, build_detail, None)
                else:
                    frame = self._adult_frame_image_bytes(name, stems)
                    if frame is not None:
                        winner = ("frame", frame, frame, "frame",
                                  {"source_size": None, "window": None},
                                  None)
                    else:
                        winner = ("none", None, None, "missing", {}, None)
            tag, crop_bytes, poster_bytes, source, build_detail, \
                faces = winner
            if tag != "none":
                backdrop_bytes = crop_bytes
            if tag == "javdb_cover":
                cover_bytes = crop_bytes
            if source == "nocrop":
                # The last candidate abstained too: ship its
                # bytes untouched rather than guess a window.
                poster_bytes, source = crop_bytes, "original"
            # Horizontal-cover reuse (feng 2026-12-15, the
            # SMBD-115 shape): no portrait official, no croppable
            # jacket from DMM/AVE, and the JavDB cover itself is
            # a landscape still -- classified still, or wide
            # (>=1.65, past the DVD jacket ratio) with no jacket
            # evidence (no wrap layout, no confident panel).
            # Ship the horizontal cover whole instead of cropping
            # a window out of it or rescuing from previews/frames.
            # A jacket-ratio cover keeps the legacy panel crop and
            # the mosaic preview rescue untouched.
            reuse_horizontal = False
            if tag == "javdb_cover" and source not in (
                    "prop", "original", "asis") and build_detail:
                size = build_detail.get("source_size") or [0, 0]
                ratio = size[0] / size[1] if size[1] else 0
                reuse_horizontal = (
                    build_detail.get("image_class") == "still"
                    or (not build_detail.get("layout")
                        and not build_detail.get("panel_confident")
                        and ratio >= 1.65))
            if reuse_horizontal:
                poster_bytes, source = crop_bytes, "original"
                build_detail = dict(build_detail, window=None)
                self._note_route("reuse_horizontal", "ok",
                                 crop_bytes)
            else:
                if faces and source in ("face", "face-wide", "wrap",
                                        "panel", "panel-veto",
                                        "center"):
                    # yamdc's check: the finished poster must still
                    # contain a face; if detection finds none there, the
                    # window was wrong — rebuild with the fixed crop.
                    if self._adult_crop_face_state(poster_bytes) is False:
                        first_outcome = (source, tuple(
                            (build_detail or {}).get("window") or ()))
                        poster_bytes, kind, build_detail = \
                            build_poster_detail(crop_bytes, code, None)
                        source = kind + "-redo"
                        if (kind, tuple((build_detail or {}).get(
                                "window") or ())) == first_outcome:
                            # RT32 blind spot (RT31 1.3): the
                            # rebuild reproduced the very outcome
                            # -- same kind, same window -- that
                            # just failed the re-check. The panel /
                            # wrap branch never consults faces, so
                            # a faces=None rebuild can re-derive
                            # the identical window and re-ship a
                            # poster already proven faceless. Do
                            # not ship it silently: fall through
                            # to the frame fallback, and failing
                            # that to the untouched source -- the
                            # same degradation ladder the centre
                            # branch below uses. (Outcome identity,
                            # not byte identity: a flat test image
                            # makes every same-size crop encode to
                            # the same bytes, while the window is
                            # what the re-check actually judged.)
                            frame = self._adult_frame_image_bytes(
                                name, stems)
                            if frame is not None:
                                poster_bytes = backdrop_bytes = frame
                                source = "frame"
                            else:
                                poster_bytes = crop_bytes
                                source = "original"
                        elif kind == "center":
                            # feng 2026-12-04: the rebuild would
                            # centre-crop the still/cover — the
                            # SIRO-1736 defect, a second cut of a
                            # non-jacket image. A face-bearing
                            # frame of the entry's own video takes
                            # its place instead (whole frame,
                            # uncropped; poster and backdrop alike,
                            # the mosaic-rescue rule below). The
                            # gated centre crop ships only when no
                            # such frame exists; the fixed panel /
                            # wrap rebuilds of a real jacket are
                            # the RT18-designed path and never
                            # detour here.
                            frame = self._adult_frame_image_bytes(
                                name, stems)
                            if frame is not None:
                                poster_bytes = backdrop_bytes = frame
                                source = "frame"
                if cover_bytes is not None and faces is not None \
                        and not faces:
                    # The JavDB cover shows no detectable face — the
                    # mosaic-censored seller cover is the known cause
                    # (a mosaic leaves the detector nothing to find).
                    # Before shipping that cover as the poster, try
                    # the title's preview stills: a face-bearing one
                    # becomes the poster (the cover stays as the
                    # backdrop). When the previews also yield no
                    # face — FC2-PPV-5014146's stills were ALL
                    # mosaic'd at the seller's source while the
                    # video itself shows the performer — the last
                    # resort is a face-bearing frame of the entry's
                    # own video, poster and backdrop alike (the
                    # whole frame, uncropped: the domestic frame
                    # rule). Detector-unavailable (faces is None)
                    # proves nothing about the cover, so both rescue
                    # attempts are skipped then, exactly as the redo
                    # check above treats None as "no information".
                    preview = self._adult_preview_poster(
                        previews, code) if previews else None
                    if preview is not None:
                        poster_bytes, source, build_detail = preview
                    else:
                        frame = self._adult_frame_image_bytes(
                            name, stems)
                        if frame is not None:
                            poster_bytes = backdrop_bytes = frame
                            source = "frame"
                if tag == "ave" and source not in ("frame", "prop"):
                    # The crop source was the AVE jacket — but keep
                    # the redo marker when the face check forced a
                    # rebuild (review 主-11: this used to overwrite
                    # it with a plain "ave", erasing the diagnostic).
                    # A frame win above keeps its own name.
                    source = "ave-redo" if source.endswith("-redo") \
                        else "ave"
        candidate_source = source
        existing_poster = next(
            (stem + "-poster.jpg" for stem in stems
             if os.path.lexists(stem + "-poster.jpg")), None)
        has_existing_poster = existing_poster is not None
        if has_existing_poster:
            source = existing_source or "existing"
        first_poster = existing_poster
        for stem in stems:
            target = stem + "-poster.jpg"
            validate_path(target, self._adult_library_root,
                          include_root=False)
            if os.path.lexists(target):
                if os.path.islink(target) or not os.path.isfile(target):
                    raise SafetyError("海报目标不是普通文件")
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if first_poster:
                os.link(first_poster, target)
                source_stat = os.lstat(first_poster)
                verify_written_file(
                    target, self._adult_library_root,
                    (source_stat.st_dev, source_stat.st_ino))
            elif poster_bytes is not None:
                atomic_write_bytes(target, poster_bytes)
                verify_written_file(target, self._adult_library_root)
                first_poster = target

        first_backdrop = None
        for stem in stems:
            target = stem + ".jpg"
            validate_path(target, self._adult_library_root,
                          include_root=False)
            if os.path.lexists(target):
                if os.path.islink(target) or not os.path.isfile(target):
                    logger.warning(
                        f"浣熊 背景图目标不是普通文件，保留原文件: {target}")
                continue
            if backdrop_bytes is None:
                continue
            try:
                os.makedirs(os.path.dirname(target), exist_ok=True)
                if first_backdrop:
                    os.link(first_backdrop, target)
                    source_stat = os.lstat(first_backdrop)
                    verify_written_file(
                        target, self._adult_library_root,
                        (source_stat.st_dev, source_stat.st_ino))
                else:
                    atomic_write_bytes(target, backdrop_bytes)
                    verify_written_file(target, self._adult_library_root)
                    first_backdrop = target
            except (OSError, SafetyError) as exc:
                logger.warning(
                    f"浣熊 背景图降级失败（保留海报） {target}: "
                    f"{type(exc).__name__}")
        if stems:
            try:
                self._adult_alias_profile_images(
                    os.path.dirname(stems[0]), os.path.basename(stems[0]))
            except (OSError, SafetyError) as exc:
                logger.warning(
                    f"浣熊 Emby 图片别名降级失败（保留主海报） "
                    f"{type(exc).__name__}")
        # RT18 gate 4: the winning build's geometry plus the full
        # source chain become the entry's poster provenance.
        detail_out = {"chain": self._cover_chain, "kind": source}
        if build_detail:
            detail_out.update(build_detail)
        detail_out["kind"] = source
        if has_existing_poster:
            detail_out["candidate_kind"] = candidate_source
        if detail_out.get("source_size") is None \
                and poster_bytes is not None:
            try:
                import io

                from PIL import Image
                with Image.open(io.BytesIO(poster_bytes)) as image:
                    detail_out["source_size"] = list(image.size)
            except Exception:
                pass
        self._last_cover_detail = detail_out
        return source

    def _adult_place_western_cover(self, stems, cover_url):
        """Write a western conclusion's official cover as-is.

        A western cover -- a ThePornDB scene poster or a source
        site's (Pornhub / FapHouse) official page cover -- is a
        finished image the source itself published, not a
        package jacket, so it never enters the jacket machinery
        (build_poster_detail: panel location, wrap windows,
        face-guided crops). RT31 proved the failure mode: the
        shared pipeline read a FapHouse landscape cover as a
        DVD wrap, located a phantom front panel in the
        photograph and shipped its rightmost slice, cutting the
        performer out of her own poster. Western covers land
        whole: poster and backdrop are the cover bytes
        themselves -- the single-image treatment the TPDB line
        has always had in effect. Provenance is recorded like
        every other landing point (RT18 gate 4): the chain
        notes the fetch and the detail records the as-is
        outcome, so the ledger can later prove no crop ever
        touched this cover. Returns "asis"; a fetch failure
        raises exactly as the shared pipeline's cover fetch
        did, before any file is written.
        """
        self._cover_chain = []
        self._last_cover_detail = None
        data = self._adult_fetch_cover(cover_url)
        try:
            import io

            from PIL import Image

            with Image.open(io.BytesIO(data)) as image:
                image.verify()
            with Image.open(io.BytesIO(data)) as image:
                image.load()
        except Exception as exc:
            # Undecodable cover: write nothing and report the
            # poster as missing; the metadata landing itself
            # must not abort (and this is not a JavDB account
            # failure, so it must not feed the breaker).
            logger.warning(
                f"浣熊 西方封面解码失败: {type(exc).__name__}")
            self._note_route("western_cover", "error",
                             error=type(exc).__name__)
            self._last_cover_detail = {
                "chain": self._cover_chain, "kind": "missing",
                "source_size": None, "window": None,
                "panel_left": None, "panel_confident": None,
                "layout": None, "veto": None}
            return "missing"
        self._note_route("western_cover", "ok", data)
        for stem in stems:
            self._adult_write_image(stem + "-poster.jpg", data)
            self._adult_write_image(stem + ".jpg", data)
        if stems:
            self._adult_alias_profile_images(
                os.path.dirname(stems[0]), os.path.basename(stems[0]))
        detail = {"chain": self._cover_chain, "kind": "asis",
                  "source_size": None, "window": None,
                  "panel_left": None, "panel_confident": None,
                  "layout": None, "veto": None}
        try:
            import io

            from PIL import Image
            with Image.open(io.BytesIO(data)) as image:
                detail["source_size"] = list(image.size)
        except Exception:
            pass
        self._last_cover_detail = detail
        return "asis"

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
        # RT18 gates 2/3: the borrowed portrait obeys the same
        # jacket discipline as the main pipeline — a wrap whose
        # panel cannot be positively located is not cropped at
        # all, the window never crosses the located panel edge
        # (or the BD-class floor), and the finished portrait
        # passes the spine veto before it ships.
        layout = jacket_layout(rgb)
        floor = None
        if layout is not None:
            if layout["suspect"]:
                return None
            floor = layout["front_left"] or layout["floor"]
        cx = (ux0 + ux1) / 2
        left = min(max(cx - win_w / 2, 0), width - win_w)
        if floor is not None and left < floor:
            left = float(floor)
            if left + win_w > width:
                return None
        top = min(max(uy0 - win_h * 0.15, 0), height - win_h)
        if (ux0 < left + 2 or uy0 < top + 2
                or ux1 > left + win_w - 2
                or uy1 > top + win_h - 2):
            return None
        cropped = rgb.crop((int(left), int(top), int(left + win_w),
                            int(top + win_h)))
        if poster_spine_veto(cropped) is not None:
            return None
        out = io.BytesIO()
        cropped.save(out, "JPEG", quality=88)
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
            if self._adult_crop_face_state(poster) is False:
                continue
            for stem in stems:
                self._adult_write_image(
                    os.path.join(lib_dir, f"{stem}-poster.jpg"), poster)
                self._adult_write_image(
                    os.path.join(lib_dir, f"{stem}.jpg"), poster)
            self._adult_alias_profile_images(lib_dir, stems[0])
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
                faces = detect_faces(raw)
                if width > target and faces:
                    cx = faces[0][0] + faces[0][2] / 2
                    left = int(min(max(cx - target / 2, 0),
                                   width - target))
                    poster_img = image.crop(
                        (left, 0, int(left + target), height))
                elif width > target:
                    poster_img = image
                else:
                    poster_img = image
                buffer = io.BytesIO()
                poster_img.save(buffer, "JPEG", quality=88)
                poster = buffer.getvalue()
                if faces and self._adult_crop_face_state(poster) is False:
                    return False
        except Exception:
            return False
        for stem in stems:
            self._adult_write_image(
                os.path.join(lib_dir, f"{stem}-poster.jpg"), poster)
            self._adult_write_image(
                os.path.join(lib_dir, f"{stem}.jpg"), raw)
        self._adult_alias_profile_images(lib_dir, stems[0])
        return True

    def _adult_place_ave_images(self, stems, jacket, code, name=None):
        """Write the AVEntertainments jacket as an entry's two images.

        The poster is cropped from the jacket by the same pipeline
        the main scrape uses (face-positioned when detection works,
        face-verified before it ships); the jacket itself becomes
        the backdrop. Existing files are replaced — unlike the main
        pipeline's keep-existing rule, this runs on the fallback
        path, where it must be able to supersede a borrowed poster.
        The re-check rebuild obeys the same boundary as the main
        pipeline (feng 2026-12-04): a centre-crop rebuild yields
        to a face-bearing frame of the entry's own video (poster
        and backdrop alike, source "frame") whenever one is
        available; the gated panel/wrap rebuilds stand. ``name``
        is the entry name the frame source is found by.
        """
        self._cover_chain = []
        self._note_route("ave", "ok", jacket)
        faces = detect_faces(jacket)
        if faces is None and self._adult_is_landscape(jacket):
            # Same detector-unavailable rule as the main
            # pipeline: no blind landscape crop. The jacket
            # ships whole as "original" so the poster retry
            # can upgrade it once detection works again.
            detail = {"source_size": self._adult_image_size(jacket),
                      "window": None,
                      "reason": "detector_unavailable"}
            self._note_route("ave", "detector_unavailable",
                             jacket, **detail)
            self._last_cover_detail = {
                "chain": self._cover_chain, "kind": "original",
                **detail}
            for stem in stems:
                self._adult_write_image(stem + "-poster.jpg", jacket)
                self._adult_write_image(stem + ".jpg", jacket)
            if stems:
                self._adult_alias_profile_images(
                    os.path.dirname(stems[0]),
                    os.path.basename(stems[0]))
            return "original"
        poster, kind, detail = build_poster_detail(jacket, code, faces)
        backdrop = jacket
        source = "ave"
        if faces and kind in ("face", "face-wide", "wrap",
                              "panel", "panel-veto", "center"):
            if self._adult_crop_face_state(poster) is False:
                first = (kind, tuple(detail.get("window") or ()))
                poster, kind, detail = build_poster_detail(
                    jacket, code, None)
                if (kind, tuple(detail.get("window") or ())) == first:
                    poster, kind = jacket, "original"
                elif kind == "center":
                    frame = self._adult_frame_image_bytes(name, stems)
                    if frame is not None:
                        poster = backdrop = frame
                        source = "frame"
        self._last_cover_detail = {
            "chain": self._cover_chain,
            "kind": source if source == "frame" else kind, **detail}
        for stem in stems:
            self._adult_write_image(stem + "-poster.jpg", poster)
            self._adult_write_image(stem + ".jpg", backdrop)
        if stems:
            self._adult_alias_profile_images(
                os.path.dirname(stems[0]), os.path.basename(stems[0]))
        return source


    # --- Javrate hit cover poster (feng 2026-12-03 17:14) ---
    # A Javrate FORMAL hit's poster is the title's official
    # cover, placed as-is: domestic official artwork tops out
    # at ~720px wide and no larger copy exists anywhere (the
    # cover hunt measured every reachable source), so the JAV
    # jacket pipeline — DMM/AVE lookups, the 1200px gates,
    # portrait cropping — deliberately does NOT run for this
    # line; its gates would only reject the one honest cover
    # the title has. Poster and fanart are the same bytes (the
    # single-image-source precedent of the western TPDB line).
    # Frame extraction is this path's fallback, never its
    # rival: the caller engages it only when this returns
    # False.

    def _adult_place_javrate_cover(self, stems, cover_url):
        """Write a Javrate hit's official cover as poster +
        fanart for each stem. Returns True when the images were
        written.

        Candidates come from javrate.cover_url_candidates (the
        CDN's near-lossless /original/ master first, the
        og:image variant last); each download goes through the
        safe-fetch machinery (_adult_fetch_cover — avking is
        allowlisted) and the bytes must fully decode as an
        image before anything is written, mirroring the frame
        path's verify-before-ship rule. Every failure — no
        candidates, a refused or failed download, undecodable
        bytes, a failed write — returns False so the caller
        falls back to the frame poster: a cover problem never
        sinks the scrape conclusion."""
        try:
            if not stems:
                return False
            data = None
            for url in cover_url_candidates(cover_url):
                try:
                    fetched = self._adult_fetch_cover(url)
                except Exception:
                    fetched = None
                if not fetched:
                    continue
                try:
                    import io
                    from PIL import Image
                    with Image.open(io.BytesIO(fetched)) as image:
                        image.verify()
                except Exception:
                    continue
                data = fetched
                break
            if data is None:
                return False
            for stem in stems:
                self._adult_write_image(stem + "-poster.jpg", data)
                self._adult_write_image(stem + ".jpg", data)
            self._adult_alias_profile_images(
                os.path.dirname(stems[0]), os.path.basename(stems[0]))
            return True
        except Exception:
            logger.warning("浣熊 Javrate 封面放置失败（回落抽帧）")
            return False

    # --- Creator-platform (MyFans) cover (feng 2026-12-04) ---
    # A creator-platform conclusion's poster is the work's
    # official MyFans cover — the one image the platform itself
    # published for the post, carried by the index mirrors on
    # the official CDN (content.mfcdn.jp, allowlisted). Placed
    # as-is for both slots (the single-image-source precedent);
    # the CDN serves WebP while the library image names say
    # .jpg, so non-JPEG bytes are re-encoded to a true JPEG
    # first — the 2026-12-02 manual record for the first such
    # title is a 756x756 JPEG made exactly this way. A cover
    # problem never sinks the conclusion: False just leaves the
    # entry poster-less with the NFO landed.

    def _adult_place_creator_cover(self, stems, cover_url):
        """Write a MyFans work's official cover as poster +
        fanart for each stem. Returns True when written."""
        try:
            if not stems or not cover_url:
                return False
            try:
                fetched = self._adult_fetch_cover(cover_url)
            except Exception:
                fetched = None
            if not fetched:
                return False
            import io
            from PIL import Image
            with Image.open(io.BytesIO(fetched)) as image:
                image.load()
                if image.format == "JPEG":
                    data = fetched
                else:
                    buffer = io.BytesIO()
                    image.convert("RGB").save(
                        buffer, format="JPEG", quality=90)
                    data = buffer.getvalue()
            for stem in stems:
                self._adult_write_image(stem + "-poster.jpg", data)
                self._adult_write_image(stem + ".jpg", data)
            self._adult_alias_profile_images(
                os.path.dirname(stems[0]), os.path.basename(stems[0]))
            return True
        except Exception:
            logger.warning("浣熊创作者平台封面放置失败")
            return False

    # --- Domestic fallback frame poster (feng 2026-12-03) ---
    # Domestic （国产） filename fallbacks get their poster from a
    # still frame of the entry's own video: domestic actors appear
    # in no borrowable photo source (the night assessment stands),
    # and a frame is the one honest image the entry itself carries
    # — nothing is fetched, guessed or invented. The JAV fallback
    # keeps its actor-photo rule and the western fallback its
    # performer-photo prototype; this path is domestic-only.
    # The frame itself is face-gated (feng 2026-12-03: 抽帧也是
    # 有底线的，用上人脸识别): candidates are face-checked with
    # the same YuNet detector as the cover pipeline, and a frame
    # showing the performer beats a merely bright one — that
    # selection is face detection's ONLY job in this path. The
    # selected frame ships AS-IS (feng 2026-12-03: 视频抽帧不用
    # 裁切, superseding the same morning's frame-window rule):
    # no crop, no window, no post-crop re-check; the poster is
    # the frame at its own aspect and the fanart is the same
    # frame. When no candidate shows a face the poster still
    # ships (the brightest frame) and the meta marker says so
    # honestly.

    _FRAME_NEAR_BLACK_LUMA = 12.0  # mean luma (0-255) below this
    # counts as a black leader / fade frame, not programme content

    def _adult_tool_run(self, argv, timeout=60):
        """Run one external tool (ffmpeg / ffprobe) and return the
        completed process. The single subprocess seam for the frame
        pipeline; unit tests inject ``_tool_runner`` to fake it."""
        runner = getattr(self, "_tool_runner", None)
        if runner is not None:
            return runner(argv, timeout)
        return subprocess.run(argv, capture_output=True,
                              timeout=timeout)

    def _adult_frame_source(self, name, stems):
        """A readable video file to grab a frame from, or None.

        The library copy wins when it already exists (scrape-pass
        re-runs). During a fresh organize the scrape apply runs
        BEFORE the deferred video link lands (video-last ordering:
        the poster must be in place before the video appears, or
        the media server builds the item without it), so the
        download-side source is read instead — the same file the
        library hardlink will point at, opened read-only and never
        modified. Symlinks are refused on both sides, matching the
        organize path's posture.
        """
        for stem in stems:
            for ext in sorted(ADULT_VIDEO_EXTS):
                candidate = stem + ext
                if os.path.isfile(candidate) \
                        and not os.path.islink(candidate):
                    return candidate
        root = getattr(self, "_adult_download_root", "") or ""
        if not root or not name:
            return None
        source = os.path.join(root, name)
        try:
            validate_path(source, root, include_root=False)
        except (SafetyError, OSError):
            return None
        if os.path.isfile(source) and not os.path.islink(source) \
                and os.path.splitext(source)[1].lower() \
                in ADULT_VIDEO_EXTS:
            return source
        if os.path.isdir(source) and not os.path.islink(source):
            videos = []
            for base, _dirs, filenames in os.walk(source):
                for filename in filenames:
                    path = os.path.join(base, filename)
                    if os.path.splitext(filename)[1].lower() \
                            in ADULT_VIDEO_EXTS \
                            and not os.path.islink(path):
                        videos.append(path)
            if videos:
                def _size(path):
                    try:
                        return os.path.getsize(path)
                    except OSError:
                        return 0
                # The largest file is the feature; trailers and
                # sample clips never win the poster.
                return max(videos, key=_size)
        return None

    def _adult_probe_duration(self, ffprobe, video):
        """Container duration in seconds via ffprobe, or None."""
        try:
            proc = self._adult_tool_run(
                [ffprobe, "-v", "error", "-show_entries",
                 "format=duration", "-of",
                 "default=noprint_wrappers=1:nokey=1", video],
                timeout=30)
            if proc.returncode != 0:
                return None
            return float(proc.stdout.decode("utf-8", "replace").strip())
        except Exception:
            return None

    def _adult_grab_frame(self, ffmpeg, video, ts, target, width=None):
        """Grab one frame at ``ts`` seconds into ``target`` (JPEG).
        Returns True when a non-empty file landed."""
        argv = [ffmpeg, "-ss", f"{ts:.2f}", "-i", video,
                "-frames:v", "1"]
        if width:
            argv += ["-vf", f"scale={width}:-2"]
        argv += ["-q:v", "4", "-y", target]
        try:
            proc = self._adult_tool_run(argv, timeout=90)
            return proc.returncode == 0 and os.path.isfile(target) \
                and os.path.getsize(target) > 0
        except Exception:
            return False

    @staticmethod
    def _frame_mean_luma(data):
        """Mean luminance (0-255) of an image's bytes, or None
        when they do not decode. Measured on a thumbnail so a 4K
        frame costs the same as a small one."""
        try:
            import io
            from PIL import Image, ImageStat
            with Image.open(io.BytesIO(data)) as image:
                gray = image.convert("L")
                gray.thumbnail((64, 64))
                return ImageStat.Stat(gray).mean[0]
        except Exception:
            return None

    @staticmethod
    def _frame_probe_faces(data):
        """Faces in a probe frame as fractions of its size, or
        None. Detection runs on the small probe — the detector's
        own input is a 640px canvas, so a 320px probe loses
        little. Only the hit itself is consumed downstream
        (selection, plus the honest meta marker — the frame
        ships uncropped), but the boxes stay fractional so the
        record never depends on which grab size lands. None
        when the detector is unavailable (its "no information"
        contract) or finds nothing: both read as "no face on
        this candidate"."""
        faces = detect_faces(data)
        if not faces:
            return None
        try:
            import io
            from PIL import Image
            with Image.open(io.BytesIO(data)) as image:
                width, height = image.size
        except Exception:
            return None
        if width <= 0 or height <= 0:
            return None
        return [(f[0] / width, f[1] / height, f[2] / width,
                 f[3] / height, f[4]) for f in faces]

    @staticmethod
    def _frame_poster_images(frame, faces=None):
        """(poster, fanart, has_face) for one extracted frame.

        No cropping at all (feng 2026-12-03: 视频抽帧不用裁切):
        the poster IS the frame at its own aspect and the fanart
        is the same frame — the grabbed bytes ship untouched, no
        re-encode, no window, no post-crop re-check. Face
        detection's only job in this path is frame SELECTION
        (the caller's); ``faces`` is passed solely so the third
        element records honestly whether the selected frame
        carries a face. None when the frame bytes do not decode
        as an image — they would ship as-is, so a corrupt grab
        must be caught here instead of written as a poster."""
        try:
            import io
            from PIL import Image
            with Image.open(io.BytesIO(frame)) as image:
                image.verify()
        except Exception:
            return None
        return frame, frame, bool(faces)

    @staticmethod
    def _adult_poster_hash(data):
        return hashlib.md5(data).hexdigest() if data else None

    def _adult_library_posters(self):
        """{poster md5: [entry lib dirs]} across the adult
        library — the uniqueness index every frame poster is
        checked against (feng 2026-12-22: 特莱莎与 lyainevan
        整包海报一模一样。根因不是串图：整包里最大的一部
        《推特[特莱莎]合集》与独立入库的特莱莎是同一份
        内容，确定性抽帧在同一时间点选了同一帧。海报必须
        每部各自不同，抽帧落盘前先避开库里已有的海报）。"""
        index = {}
        root = getattr(self, "_adult_library_root", "") or ""
        if not root or not os.path.isdir(root):
            return index
        for base, dirs, filenames in os.walk(root):
            depth = os.path.relpath(base, root).count(os.sep)
            if depth >= 2:
                dirs[:] = []
            if os.path.basename(base) == ".actors":
                dirs[:] = []
                continue
            for filename in filenames:
                if filename != "poster.jpg" \
                        and not filename.endswith("-poster.jpg"):
                    continue
                path = os.path.join(base, filename)
                try:
                    with open(path, "rb") as fh:
                        digest = hashlib.md5(fh.read()).hexdigest()
                except OSError:
                    continue
                dirs_for = index.setdefault(digest, [])
                if base not in dirs_for:
                    dirs_for.append(base)
        return index

    def _adult_poster_avoid_hashes(self, lib_dir=None):
        """Hashes of OTHER entries' posters — a new frame
        poster must not land byte-identical to any of them."""
        avoid = set()
        own = os.path.normpath(lib_dir) if lib_dir else None
        for digest, dirs_for in self._adult_library_posters().items():
            if any(os.path.normpath(d) != own for d in dirs_for):
                avoid.add(digest)
        return avoid

    def _adult_extract_frame(self, ffmpeg, ffprobe, video,
                             avoid_hashes=frozenset()):
        """(frame, has_face) of one programme frame, or None.

        ``has_face`` records whether the winning candidate was
        chosen FOR its face — the honest marker the caller files
        in the entry meta. The face boxes themselves are not
        carried downstream: the frame ships uncropped, so their
        geometry has no consumer left.

        Every candidate from frame_candidate_timestamps is
        probed small and face-checked: the first probe carrying
        a credible face wins outright, however bright an earlier
        faceless probe was — a poster is supposed to show the
        performer (feng 2026-12-03). The scan stops at that hit;
        probes are 320px grabs, so even a full miss costs little.
        When no candidate shows a face (or the detector is
        unavailable), the original brightness rule decides: the
        first probe whose mean luma clears the near-black bar,
        else the first probe — a dark frame still beats no
        poster. The winner is re-grabbed at full size; a failed
        full-size grab falls back to that candidate's probe
        bytes.
        """
        duration = self._adult_probe_duration(ffprobe, video) \
            if ffprobe else None
        probes = []  # (ts, probe bytes, mean luma), candidate order
        face_hits = []  # [(ts, normalised faces)], candidate order
        with tempfile.TemporaryDirectory(
                prefix="raccoon-frame-") as tmp:
            for index, ts in enumerate(
                    frame_candidate_timestamps(duration)):
                probe = os.path.join(tmp, f"probe{index}.jpg")
                if not self._adult_grab_frame(
                        ffmpeg, video, ts, probe, width=320):
                    continue
                try:
                    with open(probe, "rb") as fh:
                        data = fh.read()
                except OSError:
                    continue
                probes.append((ts, data, self._frame_mean_luma(data)))
                normalised = self._frame_probe_faces(data)
                if normalised:
                    face_hits.append((ts, normalised))
                    if not avoid_hashes:
                        break
            if not probes:
                return None
            # Ranked winners: face hits in candidate order, then
            # the brightness rule over the rest. With avoid_hashes
            # (posters other entries already carry) each ranked
            # candidate is grabbed full-size and checked; a
            # byte-identical frame yields to the next candidate
            # so two entries never share one poster — the same
            # content filed twice still gets two different frames.
            ranked = [(ts, faces) for ts, faces in face_hits]
            face_ts = {ts for ts, _faces in face_hits}
            bright = [ts for ts, _data, luma in probes
                      if ts not in face_ts and luma is not None
                      and luma >= self._FRAME_NEAR_BLACK_LUMA]
            ranked += [(ts, None) for ts in bright]
            ranked += [(ts, None) for ts, _data, _luma in probes
                       if ts not in face_ts and ts not in bright]
            for chosen, normalised in ranked:
                data = None
                full = os.path.join(tmp, "frame.jpg")
                if self._adult_grab_frame(ffmpeg, video, chosen, full):
                    try:
                        with open(full, "rb") as fh:
                            data = fh.read()
                    except OSError:
                        data = None
                if data is None:
                    for ts, probe_data, _luma in probes:
                        if ts == chosen:
                            data = probe_data
                            break
                if data is None:
                    continue
                if self._adult_poster_hash(data) in avoid_hashes:
                    continue
                return data, normalised is not None
            return None

    def _adult_frame_image_bytes(self, name, stems):
        """A face-bearing frame of the entry's own video as raw
        image bytes, or None — the poster pipeline's last
        resort (see _adult_place_cover_images).

        Reuses the domestic path's extraction: its scan picks
        the first candidate frame carrying a detectable face
        and reports the win through the face flag. Only a
        face-flagged win returns bytes here — when no frame
        shows a face, the extraction's brightness winner is a
        faceless frame, and a faceless frame must never
        displace the official cover, so this returns None and
        the caller keeps the cover. ``name`` is required (the
        download-side source is found by it before the video
        link lands); without it the fallback stays inert.
        Best-effort like the whole frame path: any failure is
        a quiet None."""
        try:
            if not name or not stems:
                return None
            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg:
                return None
            video = self._adult_frame_source(name, stems)
            if not video:
                return None
            extracted = self._adult_extract_frame(
                ffmpeg, shutil.which("ffprobe"), video,
                avoid_hashes=self._adult_poster_avoid_hashes(
                    os.path.dirname(stems[0])))
            if not extracted:
                return None
            frame, has_face = extracted
            if not has_face:
                return None
            built = self._frame_poster_images(frame, True)
            if not built:
                return None
            return built[0]
        except Exception:
            return None

    def _adult_frame_poster(self, name, lib_dir, stems):
        """Write a frame-grabbed poster + fanart for a domestic
        fallback entry. Returns {"face": bool} when images were
        written — the flag recording whether the selected frame
        carries a face (selection is face detection's only job
        here; the frame ships uncropped) — else None.

        Best-effort garnish by design: no ffmpeg, an unreadable
        video or a failed extraction all return False and the
        entry lands poster-less, exactly as it did before this
        path existed — a frame problem never sinks the fallback,
        never blocks the link and never re-opens the scrape
        conclusion.
        """
        try:
            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg or not stems:
                return None
            video = self._adult_frame_source(name, stems)
            if not video:
                return None
            extracted = self._adult_extract_frame(
                ffmpeg, shutil.which("ffprobe"), video,
                avoid_hashes=self._adult_poster_avoid_hashes(lib_dir))
            if not extracted:
                return None
            frame, has_face = extracted
            built = self._frame_poster_images(frame, has_face)
            if not built:
                return None
            poster, fanart, has_face = built
            for stem in stems:
                self._adult_write_image(stem + "-poster.jpg", poster)
                self._adult_write_image(stem + ".jpg", fanart)
            self._adult_alias_profile_images(lib_dir, stems[0])
            # Folder-level aliases hardlink the poster inode; a
            # re-frame (dedupe guard) must repoint them or the
            # media server keeps showing the replaced image.
            for alias in ("poster.jpg", "folder.jpg", "backdrop.jpg"):
                target = os.path.join(lib_dir, alias)
                if os.path.lexists(target):
                    self._adult_write_image(target, poster)
            return {"face": has_face,
                    "hash": self._adult_poster_hash(poster),
                    "source_video": os.path.basename(video)}
        except Exception:
            logger.warning("浣熊 国产兜底抽帧海报失败（不影响入库）")
            return None

    def _adult_poster_dedupe_guard(self):
        """巡检纠重：两部海报字节相同（同一内容两处入库、
        确定性抽帧选了同一帧）时，后落地的那部换成自己
        视频的另一帧，动态留记录。官方封面不擅自替换，
        只告警一次。每小时一轮，扫描只读海报文件。"""
        try:
            now = time.time()
            if now - float(self._state.get(
                    "adult_last_poster_dedupe", 0)) < 3600:
                return
            self._state["adult_last_poster_dedupe"] = now
            done = self._state.get("adult_done") or {}
            for digest, dirs_for in \
                    self._adult_library_posters().items():
                if len(dirs_for) < 2:
                    continue
                def _mtime(lib_dir):
                    try:
                        return max(
                            os.path.getmtime(os.path.join(lib_dir, f))
                            for f in os.listdir(lib_dir)
                            if f == "poster.jpg"
                            or f.endswith("-poster.jpg"))
                    except (OSError, ValueError):
                        return 0
                victim = max(dirs_for, key=_mtime)
                name = os.path.basename(os.path.normpath(victim))
                entry = done.get(name) or {}
                source = (entry.get("meta") or {}).get("poster_source")
                if source and source != "frame":
                    key = f"poster_dup_alert:{digest}"
                    if not self._state.get(key):
                        self._state[key] = now
                        self._record_event(
                            "poster", "海报重复",
                            f"《{name}》海报与另一部相同，"
                            "官方封面不自动替换，请人工核对")
                    continue
                result = self._adult_frame_poster(
                    name, victim, [os.path.join(victim, name)])
                if result and result.get("hash") != digest:
                    if entry.get("meta") is not None:
                        entry["meta"]["poster_hash"] = result["hash"]
                        entry["meta"]["poster_source"] = "frame"
                    self._record_event(
                        "poster", "海报已纠正",
                        f"《{name}》海报与另一部重复，"
                        "已换成自己视频的另一帧")
                    self._audit("adult_poster_dedupe", name,
                                "重复海报已换帧纠正")
            self._save_state()
        except Exception:
            logger.warning("浣熊 海报纠重巡检失败（下轮重试）")
