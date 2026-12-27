"""The window page: opened from disk, never served on a port."""
import os
import sys
from urllib.parse import urlparse
from urllib.request import url2pathname

from webview.util import needs_server

import main


def _page_path(url):
    return url2pathname(urlparse(url).path)


def test_page_needs_no_server():
    # pywebview opens its own HTTP server for any page this says needs one;
    # a plain path does, which is why the page is given as a URL
    page = os.path.join(main.get_frontend_dir(), "index.html")
    assert needs_server([page])
    assert not needs_server([main.get_frontend_url()])


def test_url_names_the_page():
    url = main.get_frontend_url()
    assert url.startswith("file:///")
    assert os.path.samefile(_page_path(url),
                            os.path.join(main.get_frontend_dir(), "index.html"))


def test_url_holds_in_the_unpacked_exe(tmp_path, monkeypatch):
    # the exe unpacks to a temp folder, whose path can hold spaces and
    # letters outside ASCII
    unpacked = tmp_path / "Temp Folder é" / "_MEI12345"
    (unpacked / "frontend").mkdir(parents=True)
    (unpacked / "frontend" / "index.html").write_text("<html></html>")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(unpacked), raising=False)
    url = main.get_frontend_url()
    assert not needs_server([url])
    assert os.path.samefile(_page_path(url),
                            unpacked / "frontend" / "index.html")
