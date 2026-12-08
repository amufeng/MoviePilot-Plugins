# -*- coding: utf-8 -*-
"""Downloader-facing forwards for the plugin instance.

The gateway (downloaders.py) owns the client-object shapes; this
mixin keeps the plugin's historical method names
(``_downloaders``, ``_call_remove``, ``_query_torrents``,
``_current_file_check`` ...) so call sites and behavior are
unchanged. It exists so the MRO keeps one home per collaborator.
"""
from .downloaders import (DownloaderGateway,
                          query_torrents as _dl_query_torrents,
                          tget as _dl_tget, thash as _dl_thash)


class TransferMixin:

    def _gateway(self):
        gateway = getattr(self, "_gateway_obj", None)
        if gateway is None:
            gateway = self._gateway_obj = DownloaderGateway(self)
        return gateway

    def _call_remove(self, inst, thash, kind=None) -> bool:
        return self._gateway().call_remove(inst, thash, kind=kind)

    @staticmethod
    def _query_torrents(instance):
        return _dl_query_torrents(instance)

    @staticmethod
    def _tget(t, *names, default=None):
        return _dl_tget(t, *names, default=default)

    @staticmethod
    def _thash(t):
        return _dl_thash(t)

    def _current_file_check(self, inst, torrent, strict_size=True, kind=None):
        """Return (ok/incomplete/unknown, present, total, missing[:5])
        for the torrent's current file mapping, checked against the
        disk. All access/API errors are unknown — never a green
        light to remove a record."""
        try:
            root, files = self._gateway().current_file_map(
                torrent, kind=kind, inst=inst)
            return self._gateway().check_file_map(root, files)
        except Exception:
            return "unknown", 0, 0, []
