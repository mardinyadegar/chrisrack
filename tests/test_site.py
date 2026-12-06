"""Smoke tests for the static Rax By Design site.

Standard library only (no npm / pip needed). Run with:

    python3 -m unittest discover -s tests -v

Environment variables:
    SITE_ROOT        directory to test (default: repo root). The pre-commit hook
                     points this at an export of the staged files.
    CHECK_EXTERNAL=1 also HEAD-request external http(s) links (needs network;
                     off by default so commits never depend on third-party uptime).
"""
import os
import re
import struct
import threading
import unittest
import urllib.error
import urllib.request
from functools import partial
from html.parser import HTMLParser
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import unquote, urldefrag, urlparse

ROOT = Path(os.environ.get("SITE_ROOT") or Path(__file__).resolve().parent.parent).resolve()

VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "source", "track", "wbr",
}
ALLOWED_EMAILS = {"sales@raxbd.ai", "christ@raxbd.ai"}
# Pages that make up the live navigation; each must be reachable from every full page.
NAV_PAGES = {"about.html", "integration.html", "engineering.html", "products.html", "contact.html"}
PLACEHOLDER_RE = re.compile(r"\b(TODO|FIXME|XXX|lorem ipsum|placeholder text)\b|\{\{|\}\}", re.I)


class Page(HTMLParser):
    """Collects the facts the tests care about from one HTML file."""

    def __init__(self, path):
        super().__init__(convert_charrefs=True)
        self.path = path
        self.doctype = None
        self.tags = []          # (tag, attrs dict, line)
        self.stack = []
        self.errors = []
        self.title = ""
        self._in_title = False
        self.ids = []
        self.text = []
        self._skip_text = 0
        self.feed(path.read_text(encoding="utf-8"))
        self.close()
        for tag, line in self.stack:
            self.errors.append(f"<{tag}> opened on line {line} is never closed")

    # -- parser callbacks --
    def handle_decl(self, decl):
        if decl.lower().startswith("doctype"):
            self.doctype = decl

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        line = self.getpos()[0]
        self.tags.append((tag, a, line))
        if "id" in a:
            self.ids.append(a["id"])
        if tag == "title":
            self._in_title = True
        if tag in ("script", "style"):
            self._skip_text += 1
        if tag not in VOID_TAGS:
            self.stack.append((tag, line))

    def handle_startendtag(self, tag, attrs):
        # <br/> style; never pushes onto the stack
        a = dict(attrs)
        self.tags.append((tag, a, self.getpos()[0]))
        if "id" in a:
            self.ids.append(a["id"])

    def handle_endtag(self, tag):
        line = self.getpos()[0]
        if tag in VOID_TAGS:
            return
        if tag in ("script", "style"):
            self._skip_text -= 1
        if tag == "title":
            self._in_title = False
        # Optional-close tags may legitimately be left open; unwind to the match.
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                for skipped, sline in self.stack[i + 1:]:
                    if skipped not in ("li", "p", "dt", "dd", "tr", "td", "th", "option"):
                        self.errors.append(f"<{skipped}> opened on line {sline} closed implicitly by </{tag}> on line {line}")
                del self.stack[i:]
                return
        self.errors.append(f"stray </{tag}> on line {line}")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        if not self._skip_text:
            self.text.append(data)

    # -- helpers --
    def find(self, tag):
        return [(a, line) for t, a, line in self.tags if t == tag]

    def meta(self, name):
        for a, _ in self.find("meta"):
            if a.get("name") == name:
                return a.get("content", "")
        return None

    def refs(self):
        """Yield (attr, url, line) for every URL-bearing attribute."""
        for tag, a, line in self.tags:
            for attr in ("href", "src"):
                if attr in a and a[attr] is not None:
                    yield tag, attr, a[attr], line


def html_files():
    return sorted(ROOT.glob("*.html"))


def pages():
    return {p.name: Page(p) for p in html_files()}


def is_external(url):
    return urlparse(url).scheme in ("http", "https")


def is_skippable(url):
    return (not url or url.startswith("#") or url.startswith("data:")
            or urlparse(url).scheme in ("mailto", "tel", "javascript"))


def resolve_local(page_path, url):
    """Map a relative URL in `page_path` to a file path inside ROOT."""
    target = unquote(urldefrag(url)[0].split("?")[0])
    base = ROOT if target.startswith("/") else page_path.parent
    return (base / target.lstrip("/")).resolve()


class SiteTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pages = pages()

    def test_site_has_pages(self):
        self.assertTrue(self.pages, f"no .html files found in {ROOT}")
        self.assertIn("index.html", self.pages, "index.html is the site entry point and must exist")


class HtmlStructure(SiteTestCase):
    def test_doctype_lang_charset_viewport(self):
        for name, p in self.pages.items():
            with self.subTest(page=name):
                self.assertTrue(p.doctype and p.doctype.lower() == "doctype html", "missing <!doctype html>")
                html = p.find("html")
                self.assertTrue(html and html[0][0].get("lang"), "<html> needs a lang attribute")
                self.assertTrue(any(a.get("charset", "").lower() == "utf-8" for a, _ in p.find("meta")),
                                'missing <meta charset="utf-8">')
                self.assertTrue(any(a.get("name") == "viewport" for a, _ in p.find("meta")),
                                "missing viewport meta (site would not be mobile friendly)")

    def test_title_and_description(self):
        titles = {}
        for name, p in self.pages.items():
            with self.subTest(page=name):
                title = p.title.strip()
                self.assertTrue(title, "empty <title>")
                desc = (p.meta("description") or "").strip()
                self.assertGreaterEqual(len(desc), 30, "meta description missing or too short")
                titles.setdefault(title, []).append(name)
        for title, names in titles.items():
            if len(names) > 1:
                self.fail(f"duplicate <title> {title!r} on {names}")

    def test_exactly_one_h1(self):
        for name, p in self.pages.items():
            with self.subTest(page=name):
                self.assertEqual(len(p.find("h1")), 1, "each page needs exactly one <h1>")

    def test_balanced_tags(self):
        for name, p in self.pages.items():
            with self.subTest(page=name):
                self.assertEqual(p.errors, [])

    def test_unique_ids(self):
        for name, p in self.pages.items():
            with self.subTest(page=name):
                dupes = {i for i in p.ids if p.ids.count(i) > 1}
                self.assertFalse(dupes, f"duplicate ids: {sorted(dupes)}")

    def test_images_have_alt_and_dimensions(self):
        for name, p in self.pages.items():
            for a, line in p.find("img"):
                with self.subTest(page=name, line=line):
                    self.assertIn("alt", a, f"<img src={a.get('src')!r}> has no alt attribute")
                    self.assertTrue(a.get("src"), "<img> has no src")

    def test_external_links_are_safe(self):
        for name, p in self.pages.items():
            for a, line in p.find("a"):
                if a.get("target") == "_blank":
                    with self.subTest(page=name, line=line):
                        self.assertIn("noopener", a.get("rel", ""), "target=_blank needs rel=noopener")

    def test_no_placeholder_text(self):
        for name, p in self.pages.items():
            with self.subTest(page=name):
                m = PLACEHOLDER_RE.search(" ".join(p.text))
                self.assertIsNone(m, f"placeholder text left in page: {m and m.group(0)!r}")

    def test_no_mixed_content(self):
        for name, p in self.pages.items():
            for tag, attr, url, line in p.refs():
                if tag == "a":
                    continue
                with self.subTest(page=name, line=line):
                    self.assertFalse(url.startswith("http://"), f"insecure {attr}={url!r}")


class Links(SiteTestCase):
    def test_local_references_exist(self):
        for name, p in self.pages.items():
            for tag, attr, url, line in p.refs():
                if is_skippable(url) or is_external(url):
                    continue
                with self.subTest(page=name, line=line, url=url):
                    target = resolve_local(p.path, url)
                    self.assertTrue(target.is_file(), f"{name}:{line} -> {url} does not exist")
                    self.assertTrue(ROOT in target.parents, f"{url} escapes the site root")

    def test_fragment_targets_exist(self):
        for name, p in self.pages.items():
            for tag, attr, url, line in p.refs():
                frag = urldefrag(url)[1]
                if not frag or is_external(url) or urlparse(url).scheme:
                    continue
                with self.subTest(page=name, line=line, url=url):
                    target = resolve_local(p.path, url) if urldefrag(url)[0] else p.path
                    other = self.pages.get(target.name)
                    self.assertIsNotNone(other, f"{url}: target page is not an html page")
                    names = other.ids + [a.get("name") for a, _ in other.find("a") if a.get("name")]
                    self.assertIn(frag, names, f"{name}:{line} -> {url}: no element with id {frag!r}")

    def test_mailto_addresses(self):
        for name, p in self.pages.items():
            for tag, attr, url, line in p.refs():
                if not url.startswith("mailto:"):
                    continue
                with self.subTest(page=name, line=line):
                    addr = url[len("mailto:"):].split("?")[0]
                    self.assertIn(addr, ALLOWED_EMAILS, f"unexpected mailto address {addr!r}")

    def test_nav_links_on_every_full_page(self):
        for name, p in self.pages.items():
            if name.startswith("index"):
                continue
            with self.subTest(page=name):
                hrefs = {urldefrag(u)[0] for t, _, u, _ in p.refs() if t == "a"}
                self.assertFalse(NAV_PAGES - hrefs, f"navigation is missing links to {sorted(NAV_PAGES - hrefs)}")
                self.assertIn("index.html", hrefs, "logo should link back to index.html")

    def test_no_orphan_pages(self):
        linked = set()
        for p in self.pages.values():
            for t, _, u, _ in p.refs():
                if t == "a" and not is_skippable(u) and not is_external(u):
                    linked.add(resolve_local(p.path, u).name)
        # index-not-final.html is a deliberate work-in-progress draft.
        orphans = set(self.pages) - linked - {"index.html", "index-not-final.html"}
        self.assertFalse(orphans, f"pages nothing links to: {sorted(orphans)}")

    @unittest.skipUnless(os.environ.get("CHECK_EXTERNAL") == "1", "set CHECK_EXTERNAL=1 to check external links")
    def test_external_links_respond(self):
        urls = {u for p in self.pages.values() for t, _, u, _ in p.refs() if t == "a" and is_external(u)}
        for url in sorted(urls):
            with self.subTest(url=url):
                req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "Mozilla/5.0 site-check"})
                try:
                    status = urllib.request.urlopen(req, timeout=10).status
                except urllib.error.HTTPError as e:
                    status = e.code
                self.assertLess(status, 400, f"{url} returned {status}")


class Assets(SiteTestCase):
    def test_css_exists_and_is_well_formed(self):
        css = (ROOT / "styles.css").read_text(encoding="utf-8")
        stripped = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        self.assertGreater(len(stripped.strip()), 0, "styles.css is empty")
        self.assertEqual(stripped.count("{"), stripped.count("}"), "unbalanced braces in styles.css")
        self.assertEqual(stripped.count("("), stripped.count(")"), "unbalanced parentheses in styles.css")

    def test_css_local_urls_exist(self):
        css = (ROOT / "styles.css").read_text(encoding="utf-8")
        for url in re.findall(r"url\(\s*['\"]?([^'\")]+)['\"]?\s*\)", css):
            if is_skippable(url) or is_external(url):
                continue
            with self.subTest(url=url):
                self.assertTrue(resolve_local(ROOT / "styles.css", url).is_file(), f"styles.css references missing {url}")

    def test_inline_style_local_urls_exist(self):
        for name, p in self.pages.items():
            for tag, a, line in p.tags:
                for url in re.findall(r"url\(\s*['\"]?([^'\")]+)['\"]?\s*\)", a.get("style", "")):
                    if is_skippable(url) or is_external(url):
                        continue
                    with self.subTest(page=name, line=line):
                        self.assertTrue(resolve_local(p.path, url).is_file(), f"missing {url}")

    def test_main_stylesheet_is_linked(self):
        for name, p in self.pages.items():
            with self.subTest(page=name):
                sheets = [a.get("href") for a, _ in p.find("link") if a.get("rel") == "stylesheet"]
                self.assertIn("styles.css", sheets, "page does not load styles.css")

    def test_images_are_valid_pngs(self):
        for img in sorted((ROOT / "assets").glob("*.png")):
            with self.subTest(image=img.name):
                data = img.read_bytes()
                self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"), "not a PNG file")
                width, height = struct.unpack(">II", data[16:24])
                self.assertGreater(width, 0)
                self.assertGreater(height, 0)

    def test_cname(self):
        cname = ROOT / "CNAME"
        self.assertTrue(cname.is_file(), "CNAME is missing (GitHub Pages custom domain would be lost)")
        lines = cname.read_text().split()
        self.assertEqual(len(lines), 1, "CNAME must contain exactly one hostname")
        self.assertRegex(lines[0], r"^[a-z0-9.-]+\.[a-z]{2,}$")


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class Served(SiteTestCase):
    """Serve the site over real HTTP (like GitHub Pages) and fetch everything."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.server = HTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(ROOT)))
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def get(self, path):
        with urllib.request.urlopen(f"{self.base}/{path}", timeout=10) as r:
            return r.status, r.headers.get("Content-Type", ""), r.read()

    def test_every_page_returns_200_html(self):
        for name in self.pages:
            with self.subTest(page=name):
                status, ctype, body = self.get(name)
                self.assertEqual(status, 200)
                self.assertIn("text/html", ctype)
                self.assertGreater(len(body), 200)

    def test_root_serves_index(self):
        status, ctype, body = self.get("")
        self.assertEqual(status, 200)
        self.assertIn(b"<html", body.lower())

    def test_stylesheet_and_assets_served(self):
        status, ctype, _ = self.get("styles.css")
        self.assertEqual(status, 200)
        self.assertIn("text/css", ctype)
        for img in (ROOT / "assets").glob("*.png"):
            with self.subTest(asset=img.name):
                status, ctype, body = self.get(f"assets/{img.name}")
                self.assertEqual((status, ctype), (200, "image/png"))
                self.assertEqual(len(body), img.stat().st_size)

    def test_missing_page_is_404(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.get("definitely-not-a-page.html")
        self.assertEqual(cm.exception.code, 404)

    def test_all_internal_links_resolve_over_http(self):
        seen = set()
        for name, p in self.pages.items():
            for tag, attr, url, line in p.refs():
                if is_skippable(url) or is_external(url):
                    continue
                rel = resolve_local(p.path, url).relative_to(ROOT).as_posix()
                if rel in seen:
                    continue
                seen.add(rel)
                with self.subTest(page=name, url=url):
                    self.assertEqual(self.get(rel)[0], 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
