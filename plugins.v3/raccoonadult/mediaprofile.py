# -*- coding: utf-8 -*-
"""Media-server profile for the adult library output.

The scraper pipeline (JavDB/AVE/javtxt, poster cropping, actor
avatar pool) is server-agnostic; what differs between frontends is
which sidecar filenames they discover.

Exactly one frontend is served at a time (feng 2026-12-05: the
old "both" mode is gone — a library tree is written for Feiniu
or for Emby, never a merged set for the two at once):

- ``feiniu``: 飞牛影视. Reads the NFO named after the video
  (``<stem>.nfo``), the poster as ``<stem>-poster.jpg`` and the
  full jacket as ``<stem>.jpg``. Actor thumbs are local paths the
  server copies into its own image store.
- ``emby``: Emby. Reads the folder-level ``movie.nfo`` as well as
  video-named NFOs, and the folder-level ``poster.jpg`` /
  ``backdrop.jpg`` / ``folder.jpg`` artwork. Actor thumbs are
  written with the plugin-side absolute paths, so the Emby
  deployment mounts the library at the same path the plugin
  sees (RT51: the path-rewriting setting is retired — there is
  no separate-path mode).
- ``ugreen``: 绿联影视 (UGOS Pro). With the library's local-info
  and same-name-NFO priority switches on, it reads the
  video-named ``<stem>.nfo``, the folder-level ``poster.jpg``
  and a folder-level background. The official docs disagree on
  the background name between firmware versions (``fanart.jpg``
  for movies, ``background.jpg`` listed for series), so both
  names are written as hard links to the same jacket. The
  Feiniu same-name jacket ``<stem>.jpg`` is NOT written: UGREEN
  treats a same-name image as a cover candidate, so the
  landscape jacket would take the poster slot. No ``movie.nfo``
  / ``folder.jpg`` / ``backdrop.jpg`` either — those are Emby
  names the UGREEN docs never mention.

A stored ``both`` value (written by installs from the dual-mode
era) normalizes to ``feiniu``: the deployment that mode served
was the Feiniu library, and Feiniu is the historical default.

This module is pure (no filesystem access) so the naming rules
are unit-testable without touching a library.
"""
PROFILE_FEINIU = "feiniu"
PROFILE_EMBY = "emby"
PROFILE_UGREEN = "ugreen"
PROFILES = (PROFILE_FEINIU, PROFILE_EMBY, PROFILE_UGREEN)


def normalize_profile(value):
    """Config value -> a known profile. ``both`` (the retired
    dual mode) and anything unknown or empty resolve to Feiniu,
    the historical behavior, so existing installs are untouched."""
    value = str(value or "").strip().lower()
    return value if value in PROFILES else PROFILE_FEINIU

