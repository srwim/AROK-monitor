"""AROK Monitor - standalone desktop app with system tray.

- pywebview window on WebView2, FastAPI server in a background thread.
- Closing the window parks AROK in the tray (preference-controlled):
  monitoring keeps running and logging; sampling drops to a low-power
  interval; analytics catch up the moment the window reopens.
- Tray right-click menu: live stats, gaming mode controls, optimize,
  update check, open window, quit.
- Second launch raises the existing window instead of starting twice.

Diagnostics: steps logged to %LOCALAPPDATA%\AROK\desktop.log; fatal
errors shown in a message box.
"""
import os
import socket
import sys
import threading
import time
import traceback
import webbrowser

HOST = "127.0.0.1"
PORT = 8420
NORMAL_INTERVAL = 3
TRAY_INTERVAL = 30  # low-power background sampling

LOG_DIR = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "AROK")
os.makedirs(LOG_DIR, exist_ok=True)
LOG = os.path.join(LOG_DIR, "desktop.log")

# console=False builds have no stdout/stderr - give them real streams
if getattr(sys, "frozen", False):
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(LOG, "a", encoding="utf-8")


def log(msg: str):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")


def fatal(msg: str):
    log("FATAL: " + msg)
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(
            None, msg[:1500] + f"\n\nFull log: {LOG}", "AROK Monitor - startup error", 0x10
        )
    except Exception:
        pass
    sys.exit(1)


def _icon_path() -> str | None:
    """Locate the brand .ico (bundled next to the exe, or in branding/ in dev)."""
    here = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    for cand in (os.path.join(here, "icon.ico"), os.path.join(here, "..", "branding", "icon.ico")):
        if os.path.exists(cand):
            return cand
    return None


def _set_window_icon(title: str = "AROK Monitor"):
    """Stamp the brand icon onto the native window via WM_SETICON.

    pywebview's WinForms window carries no icon of its own, so the taskbar
    thumbnail preview and alt-tab header show a blank/generic app. Setting
    both ICON_SMALL and ICON_BIG fixes the preview, alt-tab, and the taskbar
    button in dev mode (where the python.exe resource icon would otherwise win).
    """
    path = _icon_path()
    if not path:
        return
    try:
        import ctypes
        hwnd = ctypes.windll.user32.FindWindowW(None, title)
        if not hwnd:
            log("window icon: hwnd not found")
            return
        IMAGE_ICON, LR_LOADFROMFILE, LR_DEFAULTSIZE = 1, 0x0010, 0x0040
        WM_SETICON, ICON_SMALL, ICON_BIG = 0x0080, 0, 1
        small = ctypes.windll.user32.LoadImageW(None, path, IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
        big = ctypes.windll.user32.LoadImageW(None, path, IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE)
        if small:
            ctypes.windll.user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, small)
        if big:
            ctypes.windll.user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, big)
        log("window icon set")
    except Exception as e:
        log(f"window icon failed (non-fatal): {e}")


def _port_in_use() -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((HOST, PORT)) == 0


def _raise_existing():
    """Another instance is running - ask it to show its window, then exit."""
    try:
        import urllib.request
        urllib.request.urlopen(f"http://{HOST}:{PORT}/api/desktop/show", data=b"", timeout=5)
        log("raised existing instance's window; exiting")
    except Exception as e:
        log(f"could not raise existing instance: {e}")
    sys.exit(0)


class TrayApp:
    def __init__(self):
        self.window = None
        self.icon = None
        self.hidden = False
        self.quitting = False

    # ---- backend access (same process as the server) ----
    def _modules(self):
        import db, monitor, optimizer, updater, main
        return db, monitor, optimizer, updater, main

    def _pref(self, key) -> bool:
        import db, main
        return main.get_pref(key)

    # ---- window control ----
    def show_window(self):
        if self.window:
            try:
                self.window.show()
                self.window.restore()
            except Exception as e:
                log(f"show_window: {e}")
        self.hidden = False
        self._set_interval(NORMAL_INTERVAL)
        log("window shown - normal sampling")

    def pick_file(self, file_types=None):
        """Open a native file-open dialog and return the chosen path (or None).
        Called from the FastAPI thread via main.app.state.pick_file."""
        if not self.window:
            return None
        try:
            import webview
            ft = tuple(file_types) if file_types else ()
            try:
                result = self.window.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=False, file_types=ft)
            except (ValueError, TypeError) as e:
                # pywebview rejects file_types that aren't in the exact
                # "Description (*.ext)" form. Rather than swallow the dialog,
                # reopen it with no filter so the user can still pick a file.
                log(f"pick_file: bad file_types {ft!r} ({e}); retrying unfiltered")
                result = self.window.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=False)
            if result:
                return result[0] if isinstance(result, (list, tuple)) else result
        except Exception as e:
            log(f"pick_file: {e}")
        return None

    def hide_to_tray(self):
        self.hidden = True
        if self._pref("low_power_tray"):
            self._set_interval(TRAY_INTERVAL)
        import db
        db.log_event("tray", f"minimized to tray - background monitoring at {TRAY_INTERVAL if self._pref('low_power_tray') else NORMAL_INTERVAL}s")
        log("window hidden to tray")

    def _set_interval(self, seconds):
        import monitor
        monitor.SAMPLE_INTERVAL = seconds

    def on_closing(self):
        """pywebview closing event: cancel close + hide when pref enabled."""
        if self.quitting or not self._pref("close_to_tray"):
            return True
        # hide instead of close
        threading.Thread(target=self._hide_async, daemon=True).start()
        return False

    def _hide_async(self):
        try:
            self.window.hide()
        except Exception as e:
            log(f"hide: {e}")
        self.hide_to_tray()

    def quit(self, *_):
        self.quitting = True
        log("quit requested from tray")
        try:
            if self.icon:
                self.icon.stop()
        except Exception:
            pass
        try:
            if self.window:
                self.window.destroy()
        except Exception:
            pass

    # ---- tray menu ----
    def _stats_text(self, *_):
        try:
            import monitor
            s = monitor.latest()
            return f"CPU {s['cpu']:.0f}%  ·  MEM {s['mem']:.0f}%  ·  {s['proc_count']} procs"
        except Exception:
            return "stats unavailable"

    def _alerts_text(self, *_):
        try:
            import db
            n = len([a for a in db.recent_alerts(50) if not a["acked"]])
            return f"{n} unacknowledged alert(s)" if n else "No active alerts"
        except Exception:
            return "alerts unavailable"

    def _gaming_on(self, *_):
        import db
        return db.get_setting("gaming_mode", "0") == "1"

    def _auto_on(self, *_):
        import db
        return db.get_setting("gaming_auto", "0") == "1"

    def _toggle_gaming(self, *_):
        import optimizer
        optimizer.set_gaming(not self._gaming_on())

    def _toggle_auto(self, *_):
        import optimizer
        optimizer.set_auto(not self._auto_on())

    def _optimize(self, *_):
        import optimizer, db
        results = optimizer.run()
        db.log_event("tray", f"optimize from tray: {len(results)} action(s)")
        self._notify("AROK Optimize", f"{len(results)} recommendation(s) applied - details in the event log.")

    def _check_updates(self, *_):
        import updater
        info = updater.check()
        if info.get("update_available"):
            self._notify("AROK update available", f"{info['latest']} is out (you have {info['current']}).")
            if info.get("url"):
                webbrowser.open(info["url"])
        elif info.get("error"):
            self._notify("AROK update check failed", str(info["error"])[:120])
        else:
            self._notify("AROK is up to date", f"Version {info['current']} is the latest release.")

    def _notify(self, title, msg):
        try:
            if self.icon:
                self.icon.notify(msg, title)
        except Exception:
            pass

    def _tray_icon_image(self):
        from PIL import Image
        path = _icon_path()
        if path:
            return Image.open(path)
        # fallback: plain dark disc
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        from PIL import ImageDraw
        ImageDraw.Draw(img).ellipse([4, 4, 60, 60], fill=(52, 66, 84, 255))
        return img

    def build_tray(self):
        import pystray
        from pystray import Menu, MenuItem as Item

        menu = Menu(
            Item("Open AROK Monitor", lambda: self.show_window(), default=True),
            Menu.SEPARATOR,
            Item(self._stats_text, None, enabled=False),
            Item(self._alerts_text, None, enabled=False),
            Menu.SEPARATOR,
            Item("Gaming mode", self._toggle_gaming, checked=self._gaming_on),
            Item("Auto-detect games", self._toggle_auto, checked=self._auto_on),
            Item("Run Optimize now", self._optimize),
            Menu.SEPARATOR,
            Item("Check for updates…", self._check_updates),
            Item(f"Open in browser ({HOST}:{PORT})", lambda: webbrowser.open(f"http://{HOST}:{PORT}")),
            Menu.SEPARATOR,
            Item("Quit AROK (stop monitoring)", self.quit),
        )
        # tooltip carries the real version (updater.py is the source of truth —
        # never hardcode it here, the bump script doesn't scan for stale "v1.0")
        try:
            from updater import DISPLAY_VERSION as _ver
        except Exception:
            _ver = ""
        self.icon = pystray.Icon("AROK Monitor", self._tray_icon_image(),
                                 f"AROK Monitor {_ver}".strip(), menu)
        self.icon.run_detached()
        log("tray icon running")


def _run_server():
    try:
        import uvicorn
        import main
        log("server thread: starting uvicorn")
        uvicorn.run(main.app, host=HOST, port=PORT, log_config=None, log_level="warning")
    except Exception:
        log("server thread CRASHED:\n" + traceback.format_exc())


def start():
    log(f"=== AROK desktop starting (frozen={getattr(sys, 'frozen', False)}, pid={os.getpid()}) ===")

    if _port_in_use():
        _raise_existing()

    threading.Thread(target=_run_server, daemon=True).start()
    log("waiting for server...")
    for _ in range(100):
        if _port_in_use():
            break
        time.sleep(0.1)
    else:
        fatal("Backend server failed to start within 10 seconds.\nSee desktop.log for the server traceback.")
    log("server is up")

    app = TrayApp()

    # Give the process its own taskbar identity BEFORE any window exists.
    # Without this, Windows groups the window under the host process (python /
    # generic), so the taskbar thumbnail preview shows no app icon or name.
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("SolTek.AROK.Monitor")
        log("AppUserModelID set")
    except Exception as e:
        log(f"AppUserModelID failed (non-fatal): {e}")

    # register the window-raise hook for /api/desktop/show + mark desktop mode
    import main
    main.app.state.show_window = app.show_window
    main.app.state.pick_file = app.pick_file
    main.app.state.desktop = True

    try:
        log("importing webview")
        # WebView2 is a full Edge runtime and phones Microsoft on its own (experiment config,
        # SmartScreen, component updates, secure-DNS probes). AROK only renders a local page, so
        # switch that off. setdefault keeps an override set by the user or a test harness.
        os.environ.setdefault("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", " ".join([
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-domain-reliability",
            "--no-pings",
            # ElasticOverscroll repeats pywebview's own setting in case this replaces it
            "--disable-features=msSmartScreenProtection,DnsOverHttps,ElasticOverscroll",
        ]))
        import webview
        log(f"pywebview {getattr(webview, '__version__', '?')} imported, creating window")
        # Size to ~80% of the primary screen (clamped) so the dashboard has
        # room to breathe on big displays without overflowing small ones.
        width, height = 1440, 900
        try:
            scr = webview.screens[0]
            width = min(1680, max(1200, int(scr.width * 0.80)))
            height = min(1050, max(760, int(scr.height * 0.85)))
        except Exception:
            log("screen probe failed; using default window size")
        log(f"window size {width}x{height}")
        app.window = webview.create_window(
            "AROK Monitor",
            f"http://{HOST}:{PORT}",
            width=width,
            height=height,
            min_size=(960, 640),
            background_color="#07090f",
        )
        app.window.events.closing += app.on_closing
        # once the native window exists, stamp the brand icon on it so the
        # taskbar thumbnail / alt-tab preview identify the app correctly
        app.window.events.shown += lambda: _set_window_icon("AROK Monitor")
        app.build_tray()
        log("entering webview.start()")
        webview.start()
        log("webview loop ended")
    except Exception:
        fatal("UI failed to start:\n" + traceback.format_exc())
    finally:
        try:
            if app.icon:
                app.icon.stop()
        except Exception:
            pass


if __name__ == "__main__":
    try:
        start()
    except SystemExit:
        raise
    except Exception:
        fatal("Unhandled error:\n" + traceback.format_exc())
