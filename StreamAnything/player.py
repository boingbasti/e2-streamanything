# -*- coding: utf-8 -*-
import io
import json
import os
import sys as _sys
_PY3 = _sys.version_info[0] >= 3


def _dbg(msg):
    if not os.path.exists("/tmp/sa_debug"):
        return
    try:
        import time
        with open("/tmp/streamanything.log", "a") as f:
            f.write("[%.3f] [player] %s\n" % (time.time(), msg))
    except Exception:
        pass

from enigma import eServiceReference

try:
    from Screens.MoviePlayer import MoviePlayer
except ImportError:
    from Screens.InfoBar import MoviePlayer

_OFFLINE_VIDEO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "offline_stream.mp4")
_PLUGIN_DIR    = os.path.dirname(os.path.abspath(__file__))


def _offline_ref(name=""):
    ref = eServiceReference(4097, 0, _OFFLINE_VIDEO)
    if name:
        if _PY3:
            title = (name.decode("utf-8", "replace") if isinstance(name, bytes) else name) + " (Offline)"
        else:
            title = (name + " (Offline)").encode("utf-8") if isinstance(name, type(u"")) else (name + b" (Offline)")
        ref.setName(title)
    return ref


class SAStreamPlayer(MoviePlayer):
    ENABLE_RESUME_SUPPORT = False
    skinName = ["MoviePlayer", "InfoBar"]

    def __init__(self, session, service, streams=None, stream_index=0,
                 autoconfigure_serviceapp=True, prefer_best_quality=True):
        MoviePlayer.__init__(self, session, service)
        self.skinName = ["MoviePlayer", "InfoBar"]
        self._streams             = streams or []
        self._stream_index        = stream_index
        self._autoconfigure       = autoconfigure_serviceapp
        self._prefer_best_quality = prefer_best_quality
        self._closed               = False
        self._switching            = False
        self._target_stream_index  = stream_index
        self._switch_token         = 0
        self.onClose.append(self.__mark_closed)
        self.onLayoutFinish.append(self.__on_layout_finish)
        self.onShow.append(self._inject_logo)
        if len(self._streams) > 1:
            from Components.ActionMap import ActionMap
            self["_sa_nav"] = ActionMap(
                ["ChannelSelectBaseActions"],
                {
                    "nextBouquet": lambda: self._switch_stream(1),
                    "prevBouquet": lambda: self._switch_stream(-1),
                },
                -1,
            )

    def __mark_closed(self):
        self._closed = True
        _restore_serviceapp_settings()

    def __on_layout_finish(self):
        try:
            from twisted.internet import reactor
            reactor.callLater(0.6, self._inject_logo)
        except Exception:
            pass

    def _get_logo_path(self, stream_index):
        if not self._streams or stream_index < 0 or stream_index >= len(self._streams):
            return None
        logo = self._streams[stream_index].get("logo", "")
        if not logo:
            return None
        path = os.path.join(_PLUGIN_DIR, logo)
        return path if os.path.isfile(path) else None

    def _inject_logo(self, stream_index=None):
        if getattr(self, "_closed", True):
            return
        if stream_index is None:
            stream_index = self._stream_index
        logo_path = self._get_logo_path(stream_index)
        _dbg("_inject_logo idx=%d logo=%s" % (stream_index, logo_path or "none"))
        self._active_logo = logo_path
        if not logo_path:
            return
        try:
            from Tools.LoadPixmap import LoadPixmap
            _lp_path = logo_path if _PY3 else (logo_path.encode("utf-8") if isinstance(logo_path, type(u"")) else logo_path)
            pixmap = LoadPixmap(_lp_path)
            if not pixmap:
                _dbg("_inject_logo: LoadPixmap returned None")
                return
            injected = False
            for entry in getattr(self, "renderer", []):
                r = entry[-1] if isinstance(entry, (list, tuple)) and entry else entry
                try:
                    if type(r).__name__ == "Picon" and getattr(r, "instance", None):
                        if not getattr(r, "_sa_patched", False):
                            orig = r.changed
                            player = self
                            def _patched(what, _orig=orig, _r=r, _pl=player):
                                _orig(what)
                                p = getattr(_pl, "_active_logo", None)
                                if p:
                                    try:
                                        from Tools.LoadPixmap import LoadPixmap as _LP
                                        pp = p if _PY3 else (p.encode("utf-8") if isinstance(p, type(u"")) else p)
                                        px = _LP(pp)
                                        if px:
                                            _r.instance.setScale(2)
                                            _r.instance.setPixmap(px)
                                            _r.instance.show()
                                    except Exception as pe:
                                        _dbg("_patched setPixmap: %s" % pe)
                            r.changed = _patched
                            r._sa_patched = True
                        r.instance.setScale(2)
                        r.instance.setPixmap(pixmap)
                        r.instance.show()
                        injected = True
                except Exception as e:
                    _dbg("_inject_logo renderer error: %s" % e)
            _dbg("_inject_logo: %s (renderers=%d)" % (
                "OK" if injected else "no Picon renderer found",
                len(getattr(self, "renderer", []))))
        except Exception as e:
            _dbg("_inject_logo error: %s" % e)

    def _switch_stream(self, direction):
        _dbg("_switch_stream called direction=%d" % direction)
        
        # Calculate next target stream index immediately in main thread
        target_idx = getattr(self, "_target_stream_index", self._stream_index) + direction
        while 0 <= target_idx < len(self._streams):
            if self._streams[target_idx].get("type") != "folder":
                break
            target_idx += direction
        if target_idx < 0 or target_idx >= len(self._streams):
            return
            
        self._target_stream_index = target_idx
        item       = self._streams[target_idx]
        url        = item.get("url", "")
        name       = item.get("name", "Stream")
        player     = item.get("player", "")
        user_agent = item.get("user_agent", "")
        hls_fix    = item.get("hls_audio_fix", False)
        referer    = item.get("referer", "")
        if not url:
            return
            
        # Increment token so only the LATEST zap thread's results are applied
        self._switch_token = getattr(self, "_switch_token", 0) + 1
        current_token = self._switch_token
        
        self._switching = True
        
        import threading
        t = threading.Thread(target=self.__switch_bg,
                             args=(target_idx, url, name, player, user_agent, hls_fix, referer, current_token))
        t.daemon = True
        t.start()

    def __switch_bg(self, new_idx, url, name, player, user_agent, hls_fix, referer="", token=0):
        try:
            from . import youtube as _yt
            if _yt.is_youtube(url):
                resolved = _yt.resolve(url, best_quality=self._prefer_best_quality)
                if resolved:
                    url = resolved
        except Exception:
            pass
        try:
            from . import feratel as _ft
            if _ft.is_feratel(url):
                resolved = _ft.resolve(url)
                if resolved:
                    url = resolved
        except Exception:
            pass
        try:
            from . import skylinewebcams as _sky
            if _sky.is_skylinewebcams(url):
                resolved = _sky.resolve(url)
                if resolved:
                    url = resolved
        except Exception:
            pass
        try:
            from . import magentamusik as _mm
            if _mm.is_magentamusik(url):
                resolved = _mm.resolve(url)
                if resolved:
                    url = resolved
        except Exception:
            pass
        try:
            from . import earthcam as _ec
            if _ec.is_earthcam(url):
                resolved = _ec.resolve(url)
                if resolved:
                    url = resolved
        except Exception:
            pass
        try:
            from . import earthtv as _etv
            if _etv.is_earthtv(url):
                resolved = _etv.resolve(url)
                if resolved:
                    url = resolved
        except Exception:
            pass

        url_str, user_agent = resolve_stream_url(url, user_agent, self._prefer_best_quality, hls_fix, referer)

        def _apply():
            if getattr(self, "_switch_token", 0) != token:
                _dbg("apply skipped: newer zap token active (token=%d active=%d)" % (token, self._switch_token))
                return
            offline_call = getattr(self, "_offline_call", None)
            if offline_call is not None and offline_call.active():
                offline_call.cancel()
            self._offline_call    = None
            self._switching       = False
            if self._closed:
                return
            ref = _build_ref(url_str, name, player, user_agent, self._autoconfigure)
            self._stream_index    = new_idx
            self._showing_offline = False
            self.session.nav.playService(ref)
            try:
                reactor.callLater(0.4, self._inject_logo)
            except Exception:
                pass

        try:
            from twisted.internet import reactor
            reactor.callFromThread(_apply)
        except Exception:
            _apply()

    def leavePlayer(self):
        self.close(self._stream_index)

    def doEofInternal(self, playing):
        _dbg("doEofInternal called playing=%s streams=%d showing_offline=%s" % (
            playing, len(self._streams), getattr(self, "_showing_offline", False)))
        if getattr(self, "_showing_offline", False):
            _dbg("doEofInternal: Already showing offline stream, closing player to prevent loop/deadlock")
            self.close(self._stream_index)
            return
        if len(self._streams) > 1:
            self._showing_offline = True
            stream_name = self._streams[self._stream_index].get("name", "") if self._streams else ""
            try:
                from twisted.internet import reactor
                self._offline_call = reactor.callLater(0.5, self.session.nav.playService, _offline_ref(stream_name))
            except Exception:
                self.session.nav.playService(_offline_ref(stream_name))
            return
        self.close(self._stream_index)


def _has_serviceapp():
    return (
        os.path.exists("/usr/lib/enigma2/python/Plugins/SystemPlugins/ServiceApp")
        or os.path.exists("/usr/lib64/enigma2/python/Plugins/SystemPlugins/ServiceApp")
    )


_NEW_EXTEPLAYER3 = None


def _detect_new_exteplayer3():
    if os.path.isdir("/usr/lib/exteplayer3_deps"):
        return True
    try:
        import re
        import subprocess
        import threading
        proc = subprocess.Popen(["exteplayer3"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        chunks = []

        def _read():
            try:
                data = proc.stdout.read()
                if isinstance(data, bytes):
                    data = data.decode("utf-8", "replace")
                chunks.append(data)
            except Exception:
                pass

        reader = threading.Thread(target=_read)
        reader.daemon = True
        reader.start()
        reader.join(2.0)
        if reader.is_alive():
            try:
                proc.kill()
            except Exception:
                pass
        out = "".join(chunks)
        m = re.search(r'"EPLAYER3_EXTENDED"\s*:\s*\{\s*"version"\s*:\s*(\d+)', out or "")
        return bool(m and int(m.group(1)) >= 181)
    except Exception:
        return False


def _has_new_exteplayer3():
    global _NEW_EXTEPLAYER3
    if _NEW_EXTEPLAYER3 is None:
        _NEW_EXTEPLAYER3 = _detect_new_exteplayer3()
        _dbg("exteplayer3 >= v181 erkannt: %s" % _NEW_EXTEPLAYER3)
    return _NEW_EXTEPLAYER3


def _resolve_hls_best_variant(url, user_agent=""):
    _dbg("_resolve_hls_best_variant url=%s" % url)
    if not url.lower().split("?")[0].endswith(".m3u8"):
        _dbg("not m3u8, returning as-is")
        return url
    try:
        try:
            from urllib2 import urlopen, Request
        except ImportError:
            from urllib.request import urlopen, Request
        import re
        headers = {"User-Agent": user_agent or "Mozilla/5.0"}
        req = Request(url, headers=headers)
        resp = urlopen(req, timeout=8)
        effective_url = resp.geturl()
        content = resp.read().decode("utf-8", "replace")
        _dbg("m3u8 fetched effective_url=%s len=%d has_stream_inf=%s" % (
            effective_url, len(content), "#EXT-X-STREAM-INF" in content))
        if "#EXT-X-STREAM-INF" not in content:
            return url
        if "#EXT-X-MEDIA" in content and "TYPE=AUDIO" in content:
            _dbg("m3u8 has separate #EXT-X-MEDIA audio tracks, using _build_local_playlist")
            local_url = _build_local_playlist(url, user_agent)
            if local_url:
                return local_url
            return url
        best_bw, best_url = -1, None
        lines = content.splitlines()
        for i, line in enumerate(lines):
            if line.startswith("#EXT-X-STREAM-INF:"):
                m = re.search(r"BANDWIDTH=(\d+)", line)
                if m and i + 1 < len(lines):
                    candidate = lines[i + 1].strip()
                    if candidate and not candidate.startswith("#"):
                        bw = int(m.group(1))
                        if bw > best_bw:
                            best_bw, best_url = bw, candidate
        if best_url:
            if not best_url.startswith("http"):
                try:
                    from urlparse import urljoin
                except ImportError:
                    from urllib.parse import urljoin
                best_url = urljoin(effective_url, best_url)
            _dbg("best variant selected bw=%d url=%s" % (best_bw, best_url))
            return best_url
    except Exception as e:
        _dbg("_resolve_hls_best_variant exception: %s" % e)
    return url


def _build_local_playlist(master_url, user_agent=""):
    _dbg("_build_local_playlist url=%s" % master_url)
    if not master_url.lower().split("?")[0].endswith(".m3u8"):
        _dbg("not m3u8, skip")
        return None
    try:
        try:
            from urllib2 import urlopen, Request as _Req
            from urlparse import urljoin as _urljoin
        except ImportError:
            from urllib.request import urlopen, Request as _Req
            from urllib.parse import urljoin as _urljoin
        import re
        import threading
        try:
            from BaseHTTPServer import HTTPServer, BaseHTTPRequestHandler
        except ImportError:
            from http.server import HTTPServer, BaseHTTPRequestHandler

        headers = {"User-Agent": user_agent or "Mozilla/5.0"}
        req = _Req(master_url, headers=headers)
        resp = urlopen(req, timeout=8)
        effective_url = resp.geturl()
        content = resp.read().decode("utf-8", "replace")
        lines = content.splitlines()

        if "#EXT-X-STREAM-INF" not in content:
            return None

        best_bw, best_inf, best_url = -1, None, None
        i = 0
        while i < len(lines):
            line = lines[i]
            if line.startswith("#EXT-X-STREAM-INF"):
                m = re.search(r"BANDWIDTH=(\d+)", line)
                bw = int(m.group(1)) if m else 0
                for j in range(i + 1, len(lines)):
                    v = lines[j].strip()
                    if v and not v.startswith("#"):
                        if bw > best_bw:
                            best_bw = bw
                            best_inf = line
                            best_url = _urljoin(effective_url, v)
                        break
            i += 1

        if not best_url:
            return None

        audio_group_m = re.search(r'AUDIO="([^"]+)"', best_inf or "")
        audio_group = audio_group_m.group(1) if audio_group_m else None

        out = ["#EXTM3U", "#EXT-X-VERSION:4", "#EXT-X-INDEPENDENT-SEGMENTS", ""]
        for line in lines:
            if line.startswith("#EXT-X-MEDIA"):
                if "TYPE=AUDIO" not in line:
                    continue
                if audio_group and ('GROUP-ID="%s"' % audio_group) not in line:
                    continue
                if "DEFAULT=YES" not in line:
                    continue
                line = re.sub(
                    r'URI="([^"]+)"',
                    lambda m: 'URI="' + _urljoin(effective_url, m.group(1)) + '"',
                    line
                )
                out.append(line)
        out.extend(["", best_inf, best_url, ""])
        data = "\n".join(out).encode("utf-8")

        class _Handler(BaseHTTPRequestHandler):
            def do_HEAD(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]

        # Mehrere Requests ueber 20s bedienen: natives ServiceApp (z.B.
        # openATV mit aktivem HLS-Explorer) oder GStreamer oeffnet vor dem
        # eigentlichen Player eine Probe-Verbindung. Ein einmaliges
        # handle_request() wuerde danach sofort schliessen -> Connection refused.
        def _serve():
            import time as _time
            deadline = _time.time() + 20.0
            try:
                while True:
                    remaining = deadline - _time.time()
                    if remaining <= 0:
                        break
                    server.timeout = remaining
                    server.handle_request()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass

        t = threading.Thread(target=_serve)
        t.daemon = True
        t.start()
        return "http://127.0.0.1:%d/live.m3u8" % port
    except Exception:
        return None


def _build_referer_proxy(url, user_agent="", referer="", hls_audio_fix=False):
    # Vollständiger HLS-Proxy mit Referer-Injektion für Playlist UND Segmente.
    # Stoppt sich selbst nach 120 s Inaktivität.
    try:
        try:
            from urllib2 import urlopen, Request as _Req
            from urlparse import urljoin as _urljoin, urlparse as _urlparse, parse_qs as _parse_qs
            from urllib import quote as _quote
        except ImportError:
            from urllib.request import urlopen, Request as _Req
            from urllib.parse import urljoin as _urljoin, urlparse as _urlparse, parse_qs as _parse_qs, quote as _quote
        import re
        import threading
        import time as _time
        try:
            from BaseHTTPServer import HTTPServer, BaseHTTPRequestHandler
        except ImportError:
            from http.server import HTTPServer, BaseHTTPRequestHandler

        ua = user_agent or "Mozilla/5.0"

        def _fetch(target_url):
            hdrs = {"User-Agent": ua, "Referer": referer}
            req = _Req(target_url, headers=hdrs)
            resp = urlopen(req, timeout=10)
            return resp.read(), resp.geturl()

        def _rewrite_urls(content, base_url):
            def _rw_uri(m):
                return 'URI="/seg?url=' + _quote(_urljoin(base_url, m.group(1)), safe='') + '"'
            def _rw_seg(line):
                return "/seg?url=" + _quote(_urljoin(base_url, line), safe='')
            out = []
            for line in content.splitlines():
                if not line:
                    out.append(line)
                elif line.startswith("#EXT-X-MAP:") or (line.startswith("#EXT-X-MEDIA") and 'URI="' in line):
                    out.append(re.sub(r'URI="([^"]+)"', _rw_uri, line))
                elif not line.startswith("#"):
                    out.append(_rw_seg(line))
                else:
                    out.append(line)
            return "\n".join(out)

        def _get_playlist():
            data, eff = _fetch(url)
            content = data.decode("utf-8", "replace")
            best_inf = None
            if "#EXT-X-STREAM-INF" in content:
                lines = content.splitlines()
                best_bw, best_url = -1, None
                i = 0
                while i < len(lines):
                    if lines[i].startswith("#EXT-X-STREAM-INF"):
                        m = re.search(r"BANDWIDTH=(\d+)", lines[i])
                        bw = int(m.group(1)) if m else 0
                        for j in range(i + 1, len(lines)):
                            v = lines[j].strip()
                            if v and not v.startswith("#"):
                                if bw > best_bw:
                                    best_bw, best_inf, best_url = bw, lines[i], _urljoin(eff, v)
                                break
                    i += 1
                if not best_url:
                    return None
                data, eff = _fetch(best_url)
                content = data.decode("utf-8", "replace")
            if hls_audio_fix:
                ag = re.search(r'AUDIO="([^"]+)"', best_inf or "")
                audio_group = ag.group(1) if ag else None
                content = "\n".join(
                    l for l in content.splitlines()
                    if not (l.startswith("#EXT-X-MEDIA") and "TYPE=AUDIO" in l and (
                        (audio_group and ('GROUP-ID="%s"' % audio_group) not in l) or
                        "DEFAULT=YES" not in l
                    ))
                )
            return _rewrite_urls(content, eff).encode("utf-8")

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                try:
                    pp = _urlparse(self.path)
                    if pp.path == "/live.m3u8":
                        if _first[0] is not None:
                            pdata = _first[0]
                            _first[0] = None
                        else:
                            try:
                                pdata = _get_playlist()
                            except Exception:
                                pdata = None
                        if pdata is None:
                            self.send_response(500); self.end_headers(); return
                        self.send_response(200)
                        self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                        self.send_header("Content-Length", str(len(pdata)))
                        self.end_headers()
                        self.wfile.write(pdata)
                    elif pp.path == "/seg":
                        params  = _parse_qs(pp.query)
                        seg_url = (params.get("url") or [None])[0]
                        if not seg_url:
                            self.send_response(400); self.end_headers(); return
                        seg_data, _ = _fetch(seg_url)
                        ct = "video/mp4" if seg_url.split("?")[0].endswith((".m4s", ".mp4")) else "video/MP2T"
                        self.send_response(200)
                        self.send_header("Content-Type", ct)
                        self.send_header("Content-Length", str(len(seg_data)))
                        self.end_headers()
                        self.wfile.write(seg_data)
                    else:
                        self.send_response(404); self.end_headers()
                except Exception as ex:
                    _dbg("referer_proxy handler error: %s" % ex)
                    try: self.send_response(500); self.end_headers()
                    except Exception: pass

            def log_message(self, *a):
                pass

        # Playlist vorab laden – wir sind bereits im Hintergrundthread.
        # Schlägt das fehl (falsche URL, kein Netz, …), wird None
        # zurückgegeben und kein lokaler Server gestartet.
        try:
            _first = [_get_playlist()]
        except Exception as ex:
            _dbg("_build_referer_proxy initial fetch failed: %s" % ex)
            return None
        if _first[0] is None:
            return None

        server = HTTPServer(("127.0.0.1", 0), _Handler)
        port   = server.server_address[1]
        last   = [_time.time()]

        def _serve():
            try:
                import select as _sel
                while True:
                    r, _, _ = _sel.select([server.socket], [], [], 5.0)
                    if r:
                        server.handle_request()
                        last[0] = _time.time()
                    elif _time.time() - last[0] > 120:
                        break
            except Exception:
                pass
            try: server.server_close()
            except Exception: pass

        t = threading.Thread(target=_serve)
        t.daemon = True
        t.start()
        _dbg("_build_referer_proxy started port=%d" % port)
        return "http://127.0.0.1:%d/live.m3u8" % port
    except Exception as ex:
        _dbg("_build_referer_proxy exception: %s" % ex)
        return None


# Felder, die _configure_serviceapp_for_live() live-tunt und die deshalb vor
# der ersten Aenderung gesichert und beim Verlassen der Live-Wiedergabe
# wiederhergestellt werden muessen. debugLoggingEnabled/pcmAudioExportEnabled
# gehoeren NICHT hierher - die werden nie .save()t, nur als Kwargs an
# setExtEplayer3Settings() durchgereicht (siehe _push_serviceapp_native_settings).
_SERVICEAPP_BACKUP_FIELDS = (
    ("opts", "hls_explorer"),
    ("opts", "autoselect_stream"),
    ("opts", "hls_audio_filter"),
    ("ext3", "downmix"),
    ("ext3", "aac_swdecoding"),
    ("ext3", "hls_quality_mode"),
    ("ext3", "hls_audio_default_only"),
)

# Bekannte Settings-Dateien der drei Schwester-Plugins desselben Autors
# (StreamAnything/OeMediathek/MagentaMusik), die alle dieselbe globale
# ServiceApp-Config antasten. Fuer plugin-uebergreifendes Self-Healing, siehe
# _self_heal_all_serviceapp_backups().
_SIBLING_SERVICEAPP_BACKUP_SOURCES = (
    ("/etc/enigma2/streamanything.json",       "settings"),
    ("/etc/enigma2/oemediathek_settings.json", None),
    ("/etc/enigma2/magentamusik.json",         "settings"),
)


def _capture_serviceapp_field_values(opts, ext3):
    objs = {"opts": opts, "ext3": ext3}
    out = {}
    for obj_name, attr in _SERVICEAPP_BACKUP_FIELDS:
        obj = objs[obj_name]
        if hasattr(obj, attr):
            out["%s.%s" % (obj_name, attr)] = getattr(obj, attr).value
    return out


def _load_serviceapp_backup():
    try:
        from . import streams as _streams
        return _streams.get_config().get("settings", {}).get("serviceapp_backup")
    except Exception:
        return None


def _save_serviceapp_backup(backup):
    try:
        from . import streams as _streams
        cfg = _streams.get_config()
        cfg.setdefault("settings", {})["serviceapp_backup"] = backup
        _streams.save_config(cfg)
    except Exception:
        pass


def _clear_serviceapp_backup():
    try:
        from . import streams as _streams
        cfg = _streams.get_config()
        cfg.get("settings", {}).pop("serviceapp_backup", None)
        _streams.save_config(cfg)
    except Exception:
        pass


def _push_serviceapp_native_settings(opts, ext3):
    """Schreibt die aktuellen opts/ext3-Werte in ServiceApps globalen,
    prozessweiten C-Struct (setExtEplayer3Settings()/setServiceAppSettings()).
    Aus _configure_serviceapp_for_live() herausgezogen, damit
    _restore_serviceapp_settings() dieselbe has_*-gated Kwargs-Logik
    wiederverwenden kann - genau deren Duplizierung hat den
    debugLoggingEnabled- und pcmAudioExportEnabled-Bug verursacht
    (siehe Commits 2788571 / 2fe6cd3)."""
    try:
        from Components.config import config
        try:
            from Plugins.SystemPlugins.ServiceApp.serviceapp_caps import HAS_NATIVE_REFERER as has_new_serviceapp
        except ImportError:
            has_new_serviceapp = False

        # Auf openATV/Py3 (natives ServiceApp ohne VTi serviceapp_caps) hat
        # setExtEplayer3Settings bis zu 19 Parameter und config.plugins.serviceapp
        # kennt kein debug_logging (heisst dort 'debug'). ServiceApps eigenes
        # init_serviceapp_settings() pusht alle Felder typsicher und verlustfrei.
        if _PY3 and not has_new_serviceapp:
            try:
                from Plugins.SystemPlugins.ServiceApp.plugin import init_serviceapp_settings
                init_serviceapp_settings()
                return
            except Exception as ie:
                _dbg("_push_serviceapp_native_settings init_serviceapp_settings fallback: %s" % ie)

        from Plugins.SystemPlugins.ServiceApp.serviceapp_client import (
            setExtEplayer3Settings, setServiceAppSettings, OPTIONS_SERVICEEXTEPLAYER3
        )
        # Aeltere ServiceApp kennt debug_logging nicht. ConfigSubsection meldet
        # einen fehlenden Eintrag als KeyError, getattr() mit Default hilft daher nicht.
        try:
            debug_logging = config.plugins.serviceapp.debug_logging.value
        except (AttributeError, KeyError):
            debug_logging = False

        try:
            from Plugins.SystemPlugins.ServiceApp.serviceapp_caps import HAS_HLS_QUALITY_SELECT as has_quality_select
        except ImportError:
            has_quality_select = False
        try:
            from Plugins.SystemPlugins.ServiceApp.serviceapp_caps import HAS_DEBUG_LOGGING_CONTROL as has_debug_logging_control
        except ImportError:
            has_debug_logging_control = False
        try:
            from Plugins.SystemPlugins.ServiceApp.serviceapp_caps import HAS_PCM_AUDIO_EXPORT as has_pcm_audio_export
        except ImportError:
            has_pcm_audio_export = False

        # v181 erwartet '-a 0|1|2|3', altes serviceapp.so generiert '-a' ohne Wert → hängt
        aac_sw = False if _has_new_exteplayer3() else ext3.aac_swdecoding.value
        # debugLoggingEnabled nur mitgeben, wenn die installierte serviceapp den
        # Parameter ueberhaupt kennt - sonst wirft der C-Aufruf bei einer aelteren
        # Version einen TypeError (zu viele Argumente).
        extra_kwargs = {"debugLoggingEnabled": debug_logging} if has_debug_logging_control else {}
        # Eigene Kopie fuer setExtEplayer3Settings: pcmAudioExportEnabled kennt nur
        # dieses Setter-Paar, nicht setServiceAppSettings() weiter unten (das teilt
        # sich extra_kwargs mit). MUSS mitgegeben werden, wenn bekannt: der
        # zugrundeliegende C-Struct ist global/prozessweit, ein fehlender Parameter
        # faellt auf Pythons Default (False) zurueck und ueberschreibt damit
        # unbemerkt den im Setup gesetzten Wert - auch fuer alle spaeteren Streams
        # anderer Plugins, bis das Setup erneut gespeichert oder Enigma2 neu
        # gestartet wird.
        extra_kwargs_ext3 = dict(extra_kwargs)
        if has_pcm_audio_export and hasattr(ext3, "pcm_audio_export"):
            extra_kwargs_ext3["pcmAudioExportEnabled"] = ext3.pcm_audio_export.value

        if has_quality_select:
            hls_qm = {"auto": 0, "lowest": 1, "highest": 2}.get(ext3.hls_quality_mode.value, 0)
            setExtEplayer3Settings(
                OPTIONS_SERVICEEXTEPLAYER3,
                aac_sw,
                ext3.dts_swdecoding.value,
                ext3.wma_swdecoding.value,
                ext3.lpcm_injecion.value,
                ext3.downmix.value,
                hls_qm,
                ext3.hls_audio_default_only.value,
                **extra_kwargs_ext3
            )
        else:
            setExtEplayer3Settings(
                OPTIONS_SERVICEEXTEPLAYER3,
                aac_sw,
                ext3.dts_swdecoding.value,
                ext3.wma_swdecoding.value,
                ext3.lpcm_injecion.value,
                ext3.downmix.value,
                **extra_kwargs_ext3
            )

        if has_new_serviceapp and hasattr(opts, "hls_audio_filter"):
            setServiceAppSettings(
                OPTIONS_SERVICEEXTEPLAYER3,
                opts.hls_explorer.value,
                opts.autoselect_stream.value,
                opts.connection_speed_kb.value,
                opts.autoturnon_subtitles.value,
                opts.hls_audio_filter.value,
                **extra_kwargs
            )
        else:
            setServiceAppSettings(
                OPTIONS_SERVICEEXTEPLAYER3,
                opts.hls_explorer.value,
                opts.autoselect_stream.value,
                opts.connection_speed_kb.value,
                opts.autoturnon_subtitles.value,
                **extra_kwargs
            )
    except Exception as e:
        _dbg("_push_serviceapp_native_settings error: %s" % e)


def _restore_backup_dict(backup):
    """Wendet einen einzelnen Backup-Blob auf ServiceApps aktuelle Config an.
    Restauriert pro Feld nur, wenn der aktuelle Wert noch exakt dem zuletzt
    von HIER geschriebenen Wert entspricht (last_applied) - hat der Nutzer
    (oder ein anderes Plugin/das native Setup) den Wert seitdem bewusst
    geaendert, bleibt dieses Feld unangetastet. Gibt True zurueck, wenn der
    Backup-Block verarbeitet wurde (unabhaengig davon ob dabei tatsaechlich
    etwas geaendert wurde)."""
    if not backup:
        return False
    try:
        from Components.config import config
        key  = "serviceexteplayer3"
        opts = config.plugins.serviceapp.options[key]
        ext3 = config.plugins.serviceapp.exteplayer3[key]
        objs = {"opts": opts, "ext3": ext3}
        values       = backup.get("values", {}) or {}
        last_applied = backup.get("last_applied", {}) or {}
        for field_key, orig_value in values.items():
            obj_name, attr = field_key.split(".", 1)
            obj = objs.get(obj_name)
            if obj is None or not hasattr(obj, attr):
                continue
            cfg_item = getattr(obj, attr)
            applied = last_applied.get(field_key, cfg_item.value)
            if cfg_item.value != applied:
                continue
            if cfg_item.value != orig_value:
                cfg_item.value = orig_value
                cfg_item.save()
        _push_serviceapp_native_settings(opts, ext3)
        return True
    except Exception:
        return False


def _restore_serviceapp_settings():
    """Wird beim echten Schliessen des Live-Players aufgerufen (siehe
    SAStreamPlayer.__mark_closed). Idempotent - No-Op, wenn kein Backup
    aussteht (z.B. weil das Self-Healing es schon behandelt hat)."""
    backup = _load_serviceapp_backup()
    if not backup:
        return
    if _restore_backup_dict(backup):
        _clear_serviceapp_backup()
        _dbg("_restore_serviceapp_settings: restored")


def _restore_serviceapp_settings_from(json_path, settings_subkey):
    """Plugin-uebergreifendes Self-Healing: liest/loescht ein
    'serviceapp_backup' direkt aus der Settings-JSON eines der SCHWESTER-
    Plugins (StreamAnything/OeMediathek/MagentaMusik teilen sich dieselbe
    globale ServiceApp-Config, fuehren aber jeweils ihr eigenes, isoliertes
    Backup). Kein Fehlerfall, wenn die Datei fehlt (Plugin nicht installiert)
    oder keinen Backup-Key enthaelt."""
    try:
        if not os.path.exists(json_path):
            return
        with io.open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        settings = data.get(settings_subkey) if settings_subkey else data
        if not isinstance(settings, dict):
            return
        backup = settings.get("serviceapp_backup")
        if not backup:
            return
        if _restore_backup_dict(backup):
            del settings["serviceapp_backup"]
            content = json.dumps(data, ensure_ascii=False, indent=2)
            if not isinstance(content, bytes):
                content = content.encode("utf-8")
            tmp = json_path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(content)
            os.rename(tmp, json_path)
            _dbg("_restore_serviceapp_settings_from: healed %s" % json_path)
    except Exception:
        pass


# Referenztypen, unter denen eine der drei Schwester-Plugins ueberhaupt
# spielen kann (idServiceMP3/idServiceGstPlayer/idServiceExtEplayer3). Live-
# Praxistest hat gezeigt: ein reiner "spielt ueberhaupt irgendwas"-Check
# (jeder eServiceReference-Typ, auch normales DVB-Live-TV = Typ 1) blockiert
# die Selbstheilung praktisch IMMER, weil beim Oeffnen eines Plugins so gut
# wie nie wirklich NICHTS laeuft - es sei denn man zappt gezielt auf einen
# toten Kanal. Normales Live-TV kann aber gar keine unserer serviceapp_backup-
# Dateien erzeugt haben, blockiert die Heilung also nur unnoetig.
_SERVICEAPP_RELEVANT_REF_TYPES = (4097, 5001, 5002)


def _self_heal_all_serviceapp_backups(session):
    """Am Plugin-Menue-Einstieg (main()) aufgerufen: heilt ein liegen
    gebliebenes Backup aus einer nicht sauber beendeten Sitzung EINES DER DREI
    Schwester-Plugins, unabhaengig davon welches der drei gerade geoeffnet
    wird. Ein gefundenes Backup ist aber nicht automatisch eine Absturz-
    Leiche - es kann auch zu einer gerade noch laufenden Sitzung eines
    ANDEREN, noch offenen Plugins gehoeren. Restaurieren waere in dem Fall
    genau der Fehler, den der Mechanismus verhindern soll, nur durch die
    Hintertuer: das andere Plugin faende beim eigenen Schliessen kein Backup
    mehr vor und koennte seine echten Originalwerte nicht mehr
    wiederherstellen. Deshalb nur restaurieren, wenn der aktuell laufende
    Service NICHT von einem der Referenztypen ist, unter denen ueberhaupt
    eine dieser drei Plugins spielen kann (4097/5001/5002) - normales
    Live-TV (Typ 1) blockiert die Heilung also NICHT mehr, siehe
    _SERVICEAPP_RELEVANT_REF_TYPES. 4097 bleibt bewusst konservativ
    mitgezaehlt, da darueber sowohl der native Player als auch (je nach
    Wiedergabemodul) serviceapp laeuft und sich das von hier aus nicht sicher
    unterscheiden laesst. Deckt weiterhin NICHT den Fall ab, dass ein anderes
    Plugin offen, aber pausiert/idle ist ohne aktiven Service - bewusst
    akzeptierte Restluecke.

    Weitere bekannte, bewusst nicht geloeste Einschraenkung: Laufen zwei
    dieser Plugins zeitlich UEBERLAPPEND (selten, da Enigma2 i.d.R. nur einen
    Service gleichzeitig abspielt, aber nicht ausgeschlossen), sieht das
    zweite beim eigenen Snapshot bereits die vom ersten getunten Werte als
    "Original". Eine echte Loesung dafuer braeuchte Locking/Refcounting ueber
    alle drei Plugins hinweg - deutlich groesserer Scope als hier
    gerechtfertigt."""
    try:
        current_ref = session.nav.getCurrentlyPlayingServiceReference()
        if current_ref is not None and current_ref.type in _SERVICEAPP_RELEVANT_REF_TYPES:
            return
    except Exception:
        return
    for path, settings_subkey in _SIBLING_SERVICEAPP_BACKUP_SOURCES:
        _restore_serviceapp_settings_from(path, settings_subkey)


def _configure_serviceapp_for_live():
    try:
        from Components.config import config
        key  = "serviceexteplayer3"
        opts = config.plugins.serviceapp.options[key]
        ext3 = config.plugins.serviceapp.exteplayer3[key]

        backup = _load_serviceapp_backup()
        if backup is None:
            # Erster Aufruf dieser Sitzung (kein Re-Zap innerhalb einer schon
            # laufenden) - jetzt, VOR jeder Aenderung, die echten
            # Originalwerte sichern.
            backup = {
                "version": 1,
                "values": _capture_serviceapp_field_values(opts, ext3),
                "last_applied": {},
            }
            _save_serviceapp_backup(backup)
            _dbg("_configure_serviceapp_for_live: snapshot captured")
        else:
            _dbg("_configure_serviceapp_for_live: backup already pending, skipping snapshot")

        if not ext3.downmix.value:
            ext3.downmix.value = True; ext3.downmix.save()

        if _has_new_exteplayer3():
            # v181+: exteplayer3 parst Master-Playlist selbst → HLS-Explorer deaktivieren, kein ABR-Stutter
            if opts.hls_explorer.value:
                opts.hls_explorer.value = False; opts.hls_explorer.save()
            if opts.autoselect_stream.value:
                opts.autoselect_stream.value = False; opts.autoselect_stream.save()
        else:
            # Alte exteplayer3: HLS-Explorer an, autoselect aus, AAC SW-Decode an
            if not opts.hls_explorer.value:
                opts.hls_explorer.value = True; opts.hls_explorer.save()
            if opts.autoselect_stream.value:
                opts.autoselect_stream.value = False; opts.autoselect_stream.save()
            if not ext3.aac_swdecoding.value:
                ext3.aac_swdecoding.value = True; ext3.aac_swdecoding.save()

        try:
            from Plugins.SystemPlugins.ServiceApp.serviceapp_caps import HAS_NATIVE_REFERER as has_new_serviceapp
        except ImportError:
            has_new_serviceapp = False
        try:
            from Plugins.SystemPlugins.ServiceApp.serviceapp_caps import HAS_HLS_QUALITY_SELECT as has_quality_select
        except ImportError:
            has_quality_select = False

        if has_new_serviceapp and hasattr(opts, "hls_audio_filter"):
            if not opts.hls_audio_filter.value:
                opts.hls_audio_filter.value = True; opts.hls_audio_filter.save()

        if has_quality_select and hasattr(ext3, "hls_quality_mode"):
            if ext3.hls_quality_mode.value != "highest":
                ext3.hls_quality_mode.value = "highest"; ext3.hls_quality_mode.save()
        if has_quality_select and hasattr(ext3, "hls_audio_default_only"):
            if not ext3.hls_audio_default_only.value:
                ext3.hls_audio_default_only.value = True; ext3.hls_audio_default_only.save()

        _push_serviceapp_native_settings(opts, ext3)

        backup["last_applied"] = _capture_serviceapp_field_values(opts, ext3)
        _save_serviceapp_backup(backup)
    except Exception:
        pass


def resolve_stream_url(stream_url, user_agent="", prefer_best_quality=True, hls_audio_fix=False, referer=""):
    # Netzwerkteil von _build_ref ausgelagert (HLS-Audio-Fix und Best-
    # Quality-Aufloesung machen blockierende HTTP-Anfragen, deren DNS-
    # Aufloesung von timeout=8 nicht zuverlaessig abgedeckt wird). MUSS im
    # Hintergrundthread aufgerufen werden, nie im GUI-/Reactor-Thread, sonst
    # friert bei einem Netzwerk-Haenger der komplette Enigma2-Prozess (inkl.
    # WebIF, gleicher GIL) ein.
    url_str = stream_url.decode("utf-8", "replace") if isinstance(stream_url, bytes) else stream_url
    if "ard-mcdn.de" in url_str:
        url_str = url_str.replace("https://", "http://", 1)

    try:
        from Plugins.SystemPlugins.ServiceApp.serviceapp_caps import HAS_NATIVE_REFERER as has_new_serviceapp
    except ImportError:
        has_new_serviceapp = False

    if has_new_serviceapp:
        if referer:
            if referer == "auto":
                referer = "https://www.ard.de/"
            _dbg("[player] native referer used: %s" % referer)
            sep = "&" if ("#" in url_str or "|" in url_str) else "#"
            url_str = url_str + sep + "Referer=" + referer
        # ServiceApp löst HLS-Varianten und Audio-Groups selbst korrekt auf;
        # _resolve_hls_best_variant() würde bei CMAF-Streams die Audio-Group-
        # Verknüpfung verlieren und zu Stummton führen.
        return url_str, user_agent

    if referer:
        if referer == "auto":
            referer = "https://www.ard.de/"
        _dbg("[player] referer_proxy using referer=%s" % referer)
        local_url = _build_referer_proxy(url_str, user_agent, referer, hls_audio_fix)
        if local_url:
            return local_url, ""
    if hls_audio_fix:
        local_url = _build_local_playlist(url_str, user_agent)
        if local_url:
            return local_url, ""
    elif prefer_best_quality:
        url_str = _resolve_hls_best_variant(url_str, user_agent)
    return url_str, user_agent


def _build_ref(url, title, player, user_agent,
               autoconfigure_serviceapp=True, is_live=True):
    # Netzwerkfrei - der Aufrufer muss resolve_stream_url() bereits im
    # Hintergrundthread aufgerufen haben.
    url_str = url.decode("utf-8", "replace") if isinstance(url, bytes) else url
    if user_agent:
        sep = "&" if ("#" in url_str or "|" in url_str) else "#"
        url_str = url_str + sep + "User-Agent=" + user_agent
    url_bytes   = url_str.encode("utf-8") if not isinstance(url_str, bytes) else url_str
    title_bytes = title.encode("utf-8")   if not isinstance(title, bytes)   else title
    url_str_s   = url_str.decode("utf-8", "replace") if isinstance(url_str, bytes) else url_str
    title_str_s = title.decode("utf-8", "replace")   if isinstance(title, bytes)   else title
    if not _has_serviceapp():
        player_id = 4097
    elif player == "exteplayer3":
        if autoconfigure_serviceapp:
            _configure_serviceapp_for_live()
        player_id = 5002
    elif player == "gstplayer":
        player_id = 5001
    elif player == "default":
        if ("#" in url_str or "|" in url_str) and not _PY3:
            if autoconfigure_serviceapp:
                _configure_serviceapp_for_live()
            player_id = 5002
        else:
            player_id = 4097
    else:
        if is_live:
            if autoconfigure_serviceapp:
                _configure_serviceapp_for_live()
            player_id = 5002
        else:
            player_id = 4097
    _dbg("_build_ref player_id=%d url=%s" % (player_id, url_str_s))
    if _PY3:
        ref = eServiceReference(player_id, 0, url_str_s)
        ref.setName(title_str_s)
    else:
        ref = eServiceReference(player_id, 0, url_bytes)
        ref.setName(title_bytes)
    return ref


def play_resolved_stream(session, stream_url, title="Stream", is_live=False, player="", user_agent="",
                         autoconfigure_serviceapp=True, prefer_best_quality=True,
                         streams=None, stream_index=0, on_close=None):
    # GUI-Thread-sicher: erwartet, dass resolve_stream_url() (Netzwerkzugriff
    # fuer HLS-Audio-Fix/Best-Quality) bereits vorher im Hintergrundthread
    # gelaufen ist.
    ref = _build_ref(stream_url, title, player, user_agent,
                     autoconfigure_serviceapp, is_live)
    kw = dict(streams=streams or [],
              stream_index=stream_index,
              autoconfigure_serviceapp=autoconfigure_serviceapp,
              prefer_best_quality=prefer_best_quality)
    if callable(on_close):
        session.openWithCallback(on_close, SAStreamPlayer, ref, **kw)
    else:
        session.open(SAStreamPlayer, ref, **kw)


# ------------------------------------------------------------------
# Live-Aufnahme (Hintergrund-HLS-Downloader, kein natives Enigma2-Recording)
# ------------------------------------------------------------------
def _sanitize_filename(text):
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    allowed = set(u"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789 -_"
                 u"\xe4\xf6\xfc\xc4\xd6\xdc\xdf")
    return u"".join(c for c in text if c in allowed).strip()


def _make_recording_filepath(title, save_dir):
    import time as _time
    safe_title = _sanitize_filename(title) or "Aufnahme"
    if isinstance(save_dir, bytes):
        save_dir = save_dir.decode("utf-8", "replace")
    filename = u"%s_%s.ts" % (safe_title[:80], _time.strftime("%Y%m%d_%H%M%S"))
    path = os.path.join(save_dir, filename)
    return path if _PY3 else path.encode("utf-8")


def format_size(size_bytes):
    if size_bytes <= 0:
        return "0 KB"
    if size_bytes >= 1024 * 1024 * 1024:
        return "%.1f GB" % (size_bytes / 1024.0 / 1024.0 / 1024.0)
    if size_bytes >= 1024 * 1024:
        return "%.0f MB" % (size_bytes / 1024.0 / 1024.0)
    return "%.0f KB" % (size_bytes / 1024.0)


def format_duration(seconds):
    seconds = int(seconds)
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    if h:
        return "%d:%02d:%02d" % (h, m, s)
    return "%d:%02d" % (m, s)


def _resolve_recording_targets(master_url, user_agent=""):
    # Wie _resolve_hls_best_variant (waehlt die Bitrate mit der hoechsten
    # BANDWIDTH), liefert aber zusaetzlich die separate Audio-Media-
    # Playlist-URL mit, falls die gewaehlte Variante ihr Audio nicht selbst
    # enthaelt, sondern per eigenem #EXT-X-MEDIA-Track referenziert (z.B.
    # MagentaMusik-Live-Buehnen - siehe _build_local_playlist/[[feedback_hls_audio_tracks]]).
    # Rueckgabe: (video_media_playlist_url, audio_media_playlist_url_or_None)
    if not master_url.lower().split("?")[0].endswith(".m3u8"):
        return master_url, None
    try:
        try:
            from urllib2 import urlopen, Request
        except ImportError:
            from urllib.request import urlopen, Request
        try:
            from urlparse import urljoin
        except ImportError:
            from urllib.parse import urljoin
        import re
        headers = {"User-Agent": user_agent or "Mozilla/5.0"}
        resp = urlopen(Request(master_url, headers=headers), timeout=10)
        effective_url = resp.geturl()
        content = resp.read().decode("utf-8", "replace")
        if "#EXT-X-STREAM-INF" not in content:
            return master_url, None

        lines = content.splitlines()
        best_bw, best_inf, best_url = -1, None, None
        for i, line in enumerate(lines):
            if line.startswith("#EXT-X-STREAM-INF"):
                m = re.search(r"BANDWIDTH=(\d+)", line)
                bw = int(m.group(1)) if m else 0
                if bw > best_bw and i + 1 < len(lines):
                    candidate = lines[i + 1].strip()
                    if candidate and not candidate.startswith("#"):
                        best_bw, best_inf = bw, line
                        best_url = urljoin(effective_url, candidate)
        if not best_url:
            return master_url, None

        audio_url = None
        audio_group_m = re.search(r'AUDIO="([^"]+)"', best_inf or "")
        if audio_group_m:
            audio_group = audio_group_m.group(1)
            for line in lines:
                if (line.startswith("#EXT-X-MEDIA") and "TYPE=AUDIO" in line and
                       ('GROUP-ID="%s"' % audio_group) in line and "DEFAULT=YES" in line):
                    uri_m = re.search(r'URI="([^"]+)"', line)
                    if uri_m:
                        audio_url = urljoin(effective_url, uri_m.group(1))
                    break
        return best_url, audio_url
    except Exception:
        return master_url, None


def _first_pts(data):
    """Kleinster Zeitstempel (90 kHz) eines Segments oder None. Unterstuetzt
    MPEG-TS sowie rohes AAC/MP3 mit dem in HLS vorgeschriebenen ID3-Tag."""
    import struct
    marker = b"com.apple.streaming.transportStreamTimestamp\x00"
    if data[:3] == b"ID3":
        pos = data.find(marker, 0, 4096)
        if pos < 0:
            return None
        raw = data[pos + len(marker):pos + len(marker) + 8]
        return struct.unpack(">Q", raw)[0] & 0x1FFFFFFFF if len(raw) == 8 else None
    best = None
    buf  = bytearray(data)
    if not buf or buf[0] != 0x47:
        return None
    for pos in range(0, len(buf) - 187, 188):
        if buf[pos] != 0x47 or not buf[pos + 1] & 0x40 or not buf[pos + 3] & 0x10:
            continue
        p = pos + 4
        if buf[pos + 3] & 0x20:
            p += 1 + buf[p]
        if p + 14 > pos + 188 or buf[p] or buf[p + 1] or buf[p + 2] != 1:
            continue
        sid = buf[p + 3]
        if not (0xC0 <= sid <= 0xEF or sid == 0xBD) or not buf[p + 7] & 0x80:
            continue
        pts = (((buf[p + 9] >> 1) & 7) << 30 | buf[p + 10] << 22 | (buf[p + 11] >> 1) << 15 |
               buf[p + 12] << 7 | buf[p + 13] >> 1)
        if best is None or pts < best:
            best = pts
    return best


def _pts_diff(video_pts, audio_pts):
    # Sekunden, um die der Ton spaeter beginnt als das Bild. Unplausible Werte
    # (Spuren ohne gemeinsame Zeitbasis) werden ignoriert.
    if video_pts is None or audio_pts is None:
        return 0.0
    diff = (audio_pts - video_pts) & 0x1FFFFFFFF
    if diff > 0xFFFFFFFF:
        diff -= 0x200000000
    diff = diff / 90000.0
    return diff if abs(diff) < 60 else 0.0


class HLSRecorder(object):
    """Nimmt einen Live-HLS-Stream segmentweise auf: Media-Playlist alle paar
    Sekunden neu laden, neue Segmente per HTTP GET roh ans Ende der
    Ausgabedatei anhaengen - kein ffmpeg/Remuxing noetig, solange die Quelle
    Video+Audio in einem Segment liefert (z.B. klassische Event-/Festival-
    CDN-Streams). Gleicher Grundmechanismus wie streamlink (stream/hls.py),
    bewusst vereinfacht/sequenziell statt Thread-Pool, weil Live-Pacing
    (ein Segment alle paar Sekunden) das nicht braucht.

    Hat KEIN bekanntes Ende wie ein VOD-Download - laeuft bis die Dauer
    aufgenommen ist oder cancel() aufgerufen wird. Falls die Quelle Audio als
    separaten #EXT-X-MEDIA-Track ausliefert (z.B. MagentaMusik-Live), werden
    Video und Audio in zwei Temp-Dateien aufgenommen und am Ende per ffmpeg
    (Stream-Copy, kein Reencoding) zu einer Datei gemuxt. Damit beide synchron
    bleiben, werden zusammengehoerige Segmente immer paarweise geschrieben
    oder paarweise ausgelassen. Schlaegt das Muxen fehl, bleiben die beiden
    Teildateien erhalten statt Daten zu verlieren.
    """

    def __init__(self, url, title, save_dir, user_agent="", duration=None,
                 on_progress=None, on_done=None, on_error=None):
        import uuid
        self.rec_id      = str(uuid.uuid4())
        self.title       = title
        self.duration    = duration  # Sekunden, None = nur manueller Stop
        self.on_progress = on_progress
        self.on_done     = on_done
        self.on_error    = on_error

        self._url         = url
        self._user_agent  = user_agent
        self._cancelled   = False
        self._thread      = None
        self._downloaded  = 0
        self._segs_done   = 0
        self._started_at  = None
        self.filepath      = _make_recording_filepath(title, save_dir)

    def start(self):
        import threading
        self._thread = threading.Thread(target=self._run)
        self._thread.daemon = True
        self._thread.start()

    def cancel(self):
        self._cancelled = True

    def elapsed(self):
        if not self._started_at:
            return 0
        import time
        return time.time() - self._started_at

    def _wait(self, seconds):
        # In 0.5s-Schritten warten statt einmal lange zu schlafen, damit
        # cancel() zuegig reagiert statt bis zu target_duration zu blockieren.
        import time
        steps = int(seconds / 0.5) or 1
        for _ in range(steps):
            if self._cancelled:
                return
            time.sleep(0.5)

    def _mux(self, video_path, audio_path, out_path, audio_offset=0.0):
        import subprocess
        try:
            ffmpeg_bin = "/usr/bin/ffmpeg" if os.path.exists("/usr/bin/ffmpeg") else "ffmpeg"
            # dts_delta_threshold: Luecken durch ausgelassene Segmente in beiden
            # Spuren schliessen. Rohes AAC hat keine Zeitstempel, dort sind sie
            # immer geschlossen - im Video bliebe die Luecke sonst stehen.
            cmd = [ffmpeg_bin, "-y", "-dts_delta_threshold", "1", "-i", video_path]
            if abs(audio_offset) >= 0.01:
                cmd += ["-itsoffset", "%.3f" % audio_offset]
            cmd += ["-i", audio_path, "-c", "copy", "-map", "0:v:0", "-map", "1:a:0", out_path]
            devnull = open(os.devnull, "wb")
            rc = subprocess.call(cmd, stdout=devnull, stderr=devnull)
            devnull.close()
            if rc == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                for p in (video_path, audio_path):
                    try:
                        os.remove(p)
                    except Exception:
                        pass
                return True
        except Exception as e:
            _dbg("HLSRecorder Muxing fehlgeschlagen: %s" % e)
        return False

    def _load_playlist(self, track):
        # Laedt die Media-Playlist neu. Rueckgabe False bei Fehler.
        import re
        try:
            resp = self._urlopen(track["url"])
            track["base"] = resp.geturl()
            text = resp.read().decode("utf-8", "replace")
            track["errors"] = 0
        except Exception:
            track["errors"] += 1
            if track["errors"] >= 5:
                raise Exception("Playlist wiederholt nicht erreichbar")
            return False

        if re.search(r"#EXT-X-KEY:(?!METHOD=NONE)", text):
            raise Exception("Verschluesselte Segmente werden nicht unterstuetzt")

        m = re.search(r"#EXT-X-TARGETDURATION:(\d+)", text)
        track["target"] = max(1, int(m.group(1))) if m else 6
        m = re.search(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", text)
        track["first"] = int(m.group(1)) if m else 0
        track["ended"] = "#EXT-X-ENDLIST" in text

        # Nur (URI, Dauer) sammeln und erst beim Laden aufloesen: Playlists mit
        # langem Rueckspulfenster haben ueber 10000 Eintraege.
        segments = []
        seg_dur  = float(track["target"])
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("#EXTINF:"):
                try:
                    seg_dur = float(line[8:].split(",")[0])
                except ValueError:
                    pass
            elif line and not line.startswith("#"):
                segments.append((line, seg_dur))
        track["segments"] = segments
        return True

    def _urlopen(self, url):
        try:
            from urllib2 import urlopen, Request
        except ImportError:
            from urllib.request import urlopen, Request
        return urlopen(Request(url, headers={"User-Agent": self._user_agent or "Mozilla/5.0"}), timeout=10)

    def _load_segment(self, track, num):
        try:
            from urlparse import urljoin
        except ImportError:
            from urllib.parse import urljoin
        uri = track["segments"][num - track["first"]][0]
        for attempt in range(3):
            if self._cancelled:
                return None
            try:
                data = self._urlopen(urljoin(track["base"], uri)).read()
                if data:
                    return data
            except Exception as e:
                _dbg("HLSRecorder Segment %d, Versuch %d: %s" % (num, attempt + 1, e))
            self._wait(1)
        return None

    @staticmethod
    def _make_groups(tracks):
        # Spuren einer Gruppe werden im Gleichschritt aufgenommen. "shift" ist
        # der Abstand der Segmentnummern zur ersten Spur der Gruppe.
        for t in tracks:
            t["shift"] = 0
        if len(tracks) == 1:
            return [{"tracks": tracks, "next": -1, "rounds": 0, "recorded": 0.0, "stop_at": None}]

        def avg(t):
            tail = t["segments"][-20:]
            return sum(d for _uri, d in tail) / len(tail)

        video, audio = tracks
        if abs(avg(video) - avg(audio)) <= 0.1 * avg(video):
            diff = (audio["first"] + len(audio["segments"])) - (video["first"] + len(video["segments"]))
            # Kleine Abweichung = eine Playlist ist schon ein Segment weiter,
            # grosse Abweichung = die Spuren sind verschieden nummeriert.
            if abs(diff) > 3:
                audio["shift"] = diff
            return [{"tracks": tracks, "next": -1, "rounds": 0, "recorded": 0.0, "stop_at": None}]
        # Unterschiedlich lange Segmente: getrennt aufnehmen.
        return [{"tracks": [t], "next": -1, "rounds": 0, "recorded": 0.0, "stop_at": None} for t in tracks]

    def _record_group(self, group):
        # Haengt alle neuen Segmente der Gruppe an. Rueckgabe True = fertig.
        tracks = group["tracks"]
        first  = max(t["first"] - t["shift"] for t in tracks)
        edge   = min(t["first"] - t["shift"] + len(t["segments"]) for t in tracks)  # exklusiv

        if edge <= first:
            return all(t["ended"] for t in tracks)
        if group["next"] < 0 or group["next"] > edge + 5:
            # Live-Einstieg am aktuellen Rand, nicht am Anfang des Puffers.
            # Ebenso, wenn die Quelle ihre Nummerierung neu begonnen hat.
            group["next"] = edge - 1
        elif group["next"] < first:
            _dbg("HLSRecorder: %d Segmente nicht mehr verfuegbar" % (first - group["next"]))
            group["next"] = first

        if self.duration and group["stop_at"] is None and self.elapsed() >= self.duration:
            # Zeit ist um: nur noch laden, was bis jetzt gesendet wurde.
            group["stop_at"] = edge

        while group["next"] < edge:
            if self._cancelled:
                return True
            num = group["next"]
            if group["stop_at"] is not None and num >= group["stop_at"]:
                return True

            parts = []
            for t in tracks:
                data = self._load_segment(t, num + t["shift"])
                if data is None:
                    break
                parts.append(data)
            if self._cancelled and len(parts) < len(tracks):
                return True
            if len(parts) < len(tracks):
                # Beim naechsten Durchlauf erneut versuchen, erst danach fuer
                # alle Spuren gemeinsam auslassen.
                group["rounds"] += 1
                if group["rounds"] < 3:
                    return False
                _dbg("HLSRecorder: Segment %d ausgelassen" % num)
            else:
                for t, data in zip(tracks, parts):
                    if t["pts"] is None and not t["written"]:
                        t["pts"] = _first_pts(data)
                    t["file"].write(data)
                    t["file"].flush()
                    t["written"] += 1
                    self._downloaded += len(data)
                    self._segs_done  += 1
                t = tracks[0]
                group["recorded"] += t["segments"][num + t["shift"] - t["first"]][1]
                if self.on_progress:
                    try:
                        self.on_progress(self)
                    except Exception:
                        pass
            group["rounds"] = 0
            group["next"]   = num + 1
            if self.duration and group["recorded"] >= self.duration:
                return True

        if group["stop_at"] is not None:
            return True
        return all(t["ended"] for t in tracks)

    def _run(self):
        tracks = []
        try:
            import time

            if not self._url.lower().split("?")[0].endswith(".m3u8"):
                raise Exception("Aufnahme wird aktuell nur für HLS (.m3u8) Streams unterstützt")

            self._started_at = time.time()

            video_url, audio_url = _resolve_recording_targets(self._url, self._user_agent)

            paths = [self.filepath]
            if audio_url:
                base  = self.filepath[:-3] if self.filepath.endswith(".ts") else self.filepath
                paths = [base + ".video.ts", base + ".audio.ts"]
            for url, path in zip((video_url, audio_url), paths):
                tracks.append({"url": url, "file": open(path, "wb"), "errors": 0, "target": 6,
                               "written": 0, "pts": None, "segments": []})

            failure = None
            try:
                self._record(tracks)
            except Exception as e:
                failure = e
            for t in tracks:
                t["file"].close()

            # Auch nach einem Abbruch muxen, damit das bisher Aufgenommene
            # abspielbar ist.
            if audio_url and all(t["written"] for t in tracks):
                offset = _pts_diff(tracks[0]["pts"], tracks[1]["pts"])
                _dbg("HLSRecorder: Tonversatz %.3f s" % offset)
                self._mux(paths[0], paths[1], self.filepath, offset)
            if failure is None and not self._cancelled and not all(t["written"] for t in tracks):
                failure = Exception("Keine Daten empfangen")
            if failure is not None:
                raise failure

            if self.on_done:
                try:
                    self.on_done(self)
                except Exception:
                    pass
        except Exception as e:
            _dbg("HLSRecorder error: %s" % e)
            if self.on_error:
                try:
                    self.on_error(self, e)
                except Exception:
                    pass
        finally:
            for t in tracks:
                t["file"].close()

    def _record(self, tracks):
        import time
        groups = None
        while not self._cancelled:
            started = time.time()
            loaded  = [self._load_playlist(t) for t in tracks]
            if not all(loaded):
                if self.duration and self.elapsed() >= self.duration + 60:
                    return
                self._wait(5)
                continue
            if groups is None and all(t["segments"] for t in tracks):
                groups = self._make_groups(tracks)
            if groups is not None:
                groups = [g for g in groups if not self._record_group(g)]
                if not groups:
                    return
            elif all(t["ended"] for t in tracks) or (self.duration and self.elapsed() >= self.duration):
                return
            # Die Ladezeit zaehlt mit, sonst faellt die Aufnahme immer weiter
            # hinter den Livestream zurueck.
            pause = min(t["target"] for t in tracks) - (time.time() - started)
            self._wait(max(0.5, pause))
