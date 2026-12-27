"""Wrye Bash Nexus Downloader — Python port entrypoint."""
import os
import sys
import threading
from pathlib import Path

import webview

from api import Api
from config import Config
import instance
import tray


def get_frontend_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.join(sys._MEIPASS, "frontend")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "frontend")


def get_frontend_url() -> str:
    """The page as a file:// URL. Given a plain path, pywebview serves the
    folder through an HTTP server of its own on a local port; WebView2 opens
    a file:// URL itself, so no port is opened."""
    return Path(get_frontend_dir(), "index.html").as_uri()


def main():
    args = sys.argv[1:]

    # Handle CLI flags
    if args:
        flag = args[0].lower()
        if flag == "--register":
            import registry
            registry.register()
            print("Registered as nxm:// protocol handler.")
            return
        elif flag == "--deregister":
            import registry
            registry.deregister()
            print("Deregistered nxm:// protocol handler.")
            return
        elif flag == "--register-modl":
            import registry
            registry.register_modl()
            print("Registered as modl:// protocol handler.")
            return
        elif flag == "--deregister-modl":
            import registry
            registry.deregister_modl()
            print("Deregistered modl:// protocol handler.")
            return
        elif flag == "--check-updates":
            import updates
            sys.exit(updates.main(args[1:]))
        elif flag == "--check-list":
            import updates
            sys.exit(updates.main_list())

    # Wrye Bash's download request, on standard input
    request = None
    if args and args[0].lower() == "--download-list":
        import update_downloads
        try:
            request = update_downloads.parse_download_request(sys.stdin.buffer.read())
        except (AttributeError, OSError, ValueError):  # no stdin, or not a request
            sys.exit(2)

    # Detect nxm:// or modl:// URL in argv
    link_url = ""
    for arg in args:
        lower = arg.lower()
        if lower.startswith("nxm://") or lower.startswith("modl://"):
            link_url = arg
            break

    # Single-instance gate
    is_primary = instance.try_be_primary()
    if not is_primary:
        if request is not None:
            instance.send_to_primary(request.line())
        elif link_url:
            instance.send_to_primary(link_url)
        return

    # Load config
    cfg = Config.load()

    # Window reference (mutable list so Api can access it)
    window_ref = []
    api = Api(cfg, window_ref)

    # IPC handler: when secondary sends a URL or a download request
    def on_ipc_receive(url: str):
        lower = url.lower()
        if lower.startswith("modl://"):
            api.handle_modl_url(url)
        elif lower.startswith("nxm://"):
            api.handle_nxm_url(url)
        elif url.startswith("{"):
            import update_downloads
            try:
                api.handle_update_request(update_downloads.parse_download_request(url))
            except ValueError:
                pass  # not a request: dropped, like any other stray message
        w = window_ref[0] if window_ref else None
        if w:
            w.show()

    instance.set_receive_handler(on_ipc_receive)

    # Handle initial link after window loads
    def on_loaded():
        if request is not None:
            api.handle_update_request(request)
        elif link_url:
            lower = link_url.lower()
            if lower.startswith("modl://"):
                api.handle_modl_url(link_url)
            else:
                api.handle_nxm_url(link_url)

    # Create window
    window = webview.create_window(
        title="Wrye Bash Nexus Downloader",
        url=get_frontend_url(),
        js_api=api,
        width=800,
        height=500,
        min_size=(600, 300),
    )
    window_ref.append(window)

    # Close handler
    def on_closing():
        if cfg.minimize_to_tray:
            window.hide()
            return False  # prevent close
        instance.release_primary()
        return True  # allow close

    window.events.closing += on_closing
    window.events.loaded += on_loaded

    # Start tray
    def show_window():
        window.show()
        from focus import bring_to_front
        bring_to_front()

    def exit_app():
        instance.release_primary()
        os._exit(0)

    tray.start_tray(on_show=show_window, on_exit=exit_app)

    # Start webview (blocks)
    webview.start(debug=False)

    # Cleanup
    instance.release_primary()


if __name__ == "__main__":
    main()
