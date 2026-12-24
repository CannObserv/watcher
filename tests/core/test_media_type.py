"""Tests for media-type dispatch helpers (#168 slice 2)."""

import co_core.pure.extract as co_extract
import pytest

from src.core import media_type as watcher_media_type
from src.core.media_type import (
    AMBIGUOUS_MEDIA_TYPES,
    extension_media_type,
    media_type_essence_of,
    resolve_dispatch_essence,
)

_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"


class TestDispatchIsCoCores:
    """#324: the dispatch rule lives in co-core; this module only re-exports it.

    cannobserv#486 D1: the issuer resolves the essence and puts it on the
    ``content.process`` command; the processor dispatches on it and never
    re-resolves (#366). So watcher must run co-core's function at the pinned
    version — a byte-identical copy drifts the first time co-core edits it, and
    the bump would not reach it. Identity, not equality of results.
    """

    def test_every_public_name_is_the_co_core_object(self):
        for name in (
            "AMBIGUOUS_MEDIA_TYPES",
            "extension_media_type",
            "media_type_essence_of",
            "resolve_dispatch_essence",
        ):
            assert getattr(watcher_media_type, name) is getattr(co_extract, name), name

    def test_ambiguous_set_is_the_shared_one(self):
        assert AMBIGUOUS_MEDIA_TYPES is co_extract.AMBIGUOUS_MEDIA_TYPES


class TestMediaTypeEssenceOf:
    def test_strips_params_and_lowercases(self):
        assert media_type_essence_of("Text/HTML; charset=utf-8") == "text/html"

    def test_plain_type_unchanged(self):
        assert media_type_essence_of("application/pdf") == "application/pdf"

    def test_none_and_empty(self):
        assert media_type_essence_of(None) is None
        assert media_type_essence_of("") is None
        assert media_type_essence_of("   ") is None


class TestExtensionMediaType:
    def test_known_extensions(self):
        assert extension_media_type("https://x.gov/a.pdf") == "application/pdf"
        assert extension_media_type("https://x.gov/data.csv") == "text/csv"
        assert extension_media_type("https://x.gov/sheet.xlsx") == _XLSX
        assert extension_media_type("https://x.gov/page.html") == "text/html"

    def test_feed_extensions(self):
        # #366: co-core 0.32.0 (cannobserv#523) adds the XML essences Processor's
        # XmlExtractor takes; watcher must resolve them too, as Processor never re-resolves.
        assert extension_media_type("https://x.gov/feed.xml") == "application/xml"
        assert extension_media_type("https://x.gov/feed.rss") == "application/rss+xml"
        assert extension_media_type("https://x.gov/feed.atom") == "application/atom+xml"

    def test_json_extension(self):
        # #408: co-core 0.38.0 (cannobserv#354) maps .json to the essence Processor's
        # JsonExtractor takes; adopted at 0.48.2, measured 0 active items moving.
        assert extension_media_type("https://x.gov/data.json") == "application/json"
        assert extension_media_type("https://x.gov/DATA.JSON?v=2") == "application/json"

    @pytest.mark.parametrize(
        ("path", "essence"),
        [
            ("rules.doc", "application/msword"),
            ("rules.docx", _DOCX),
            ("slides.ppt", "application/vnd.ms-powerpoint"),
            ("slides.pptx", _PPTX),
            ("bundle.zip", "application/zip"),
            ("scan.png", "image/png"),
        ],
    )
    def test_no_text_extensions(self, path, essence):
        # #541: co-core 0.59.0 (cannobserv#914). Processor gives these no text, where an
        # unknown type goes to its HTML extractor and comes back as garbage.
        assert extension_media_type(f"https://x.gov/{path}") == essence

    def test_xls_is_left_unresolved(self):
        # #541: servers send the .xls type for a CSV too, so co-core leaves it out on purpose.
        assert extension_media_type("https://x.gov/sheet.xls") is None

    def test_query_string_ignored(self):
        assert extension_media_type("https://x.gov/a.pdf?v=2") == "application/pdf"

    def test_no_extension_or_url(self):
        assert extension_media_type("https://x.gov/page") is None
        assert extension_media_type("") is None
        assert extension_media_type(None) is None


class TestResolveDispatchEssence:
    def test_informative_header_wins(self):
        assert (
            resolve_dispatch_essence("application/pdf", "https://x.gov/a.html") == "application/pdf"
        )

    def test_ambiguous_header_falls_back_to_extension(self):
        assert (
            resolve_dispatch_essence("application/octet-stream", "https://x.gov/a.pdf")
            == "application/pdf"
        )
        assert resolve_dispatch_essence("text/plain", "https://x.gov/data.csv") == "text/csv"

    def test_ambiguous_header_falls_back_to_feed_extension(self):
        # #366: before 0.32.0 these resolved to the header's essence and Processor
        # extracted them as HTML.
        assert (
            resolve_dispatch_essence("application/octet-stream", "https://x.gov/feed.xml")
            == "application/xml"
        )
        assert (
            resolve_dispatch_essence("binary/octet-stream", "https://x.gov/feed.rss")
            == "application/rss+xml"
        )
        assert resolve_dispatch_essence("text/plain", "https://x.gov/feed.atom") == (
            "application/atom+xml"
        )
        assert resolve_dispatch_essence(None, "https://x.gov/feed.xml") == "application/xml"

    def test_ambiguous_or_missing_header_falls_back_to_json_extension(self):
        # #408: through 0.37.0 these resolved to the header's essence, so HTML.
        assert resolve_dispatch_essence(None, "https://x.gov/data.json") == "application/json"
        assert (
            resolve_dispatch_essence("text/plain; charset=utf-8", "https://x.gov/data.json")
            == "application/json"
        )

    def test_informative_header_wins_over_json_extension(self):
        assert resolve_dispatch_essence("text/html", "https://x.gov/data.json") == "text/html"

    def test_informative_xml_header_wins_over_feed_extension(self):
        # Tailscale's feed: served as text/xml, so it resolves the same on 0.19.7 and 0.32.0.
        assert resolve_dispatch_essence("text/xml", "https://x.gov/feed.rss") == "text/xml"

    @pytest.mark.parametrize("header", ["application/force-download", "application/x-download"])
    def test_download_header_falls_back_to_extension(self, header):
        # #541: a download header says how to save the file, not what it is.
        assert resolve_dispatch_essence(header, "https://x.gov/a.pdf") == "application/pdf"
        # Known limit (cannobserv#914): no extension, nothing to resolve from.
        assert resolve_dispatch_essence(header, "https://x.gov/download?id=5") == header

    def test_ambiguous_or_missing_header_falls_back_to_word_extension(self):
        for header in ("application/octet-stream", "text/plain", None):
            assert resolve_dispatch_essence(header, "https://x.gov/rules.docx") == _DOCX, header

    def test_ambiguous_header_on_xls_returns_header_essence(self):
        assert (
            resolve_dispatch_essence("application/octet-stream", "https://x.gov/sheet.xls")
            == "application/octet-stream"
        )

    def test_informative_header_wins_over_word_extension(self):
        assert resolve_dispatch_essence("text/html", "https://x.gov/rules.docx") == "text/html"

    def test_missing_header_uses_extension(self):
        assert resolve_dispatch_essence(None, "https://x.gov/a.pdf") == "application/pdf"

    def test_ambiguous_header_no_extension_returns_header_essence(self):
        # Resolves to the ambiguous essence; the processor maps it to the HTML fallback.
        assert (
            resolve_dispatch_essence("application/octet-stream", "https://x.gov/page")
            == "application/octet-stream"
        )

    def test_nothing_informative_returns_none(self):
        assert resolve_dispatch_essence(None, "https://x.gov/page") is None
