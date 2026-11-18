from pathlib import Path
import sys
from threading import Event, Thread
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import fetch_docs_pages as docs


DOCUMENT = """
<div id="documenter">
<nav><a href="/Project/stable/guide/">Guide</a></nav>
<main id="documenter-page">
<h1>Solver <code>API</code></h1>
<p>Find roots with bracketed numerical methods.</p>
<p>This later paragraph stays outside the excerpt.</p>
<h2>Parameter sweeps</h2>
<p>Repeat a calculation over a parameter grid.</p>
<a href="/Project/dev/guide/">Development</a>
<a href="/Other/stable/guide/">Other project</a>
<a href="https://elsewhere.test/Project/stable/">Other host</a>
</main></div>
"""


class PublicPagesTest(unittest.TestCase):
    def test_one_host_backoff_does_not_block_another_host(self):
        fetches = docs.Fetches(Path("unused"))
        fetches.next["slow.example"] = time.monotonic() + 1
        fast_done = Event()
        slow = Thread(target=fetches.pace, args=("slow.example", 1))
        fast = Thread(target=lambda: (fetches.pace("fast.example", 1), fast_done.set()))
        slow.start()
        time.sleep(0.05)
        fast.start()
        try:
            self.assertTrue(fast_done.wait(0.5))
        finally:
            fast.join()
            slow.join()

    def test_extracts_sections_and_stays_inside_version(self):
        page = docs.Page()
        page.feed(DOCUMENT)
        source = "https://owner.github.io/Project/stable/"
        self.assertTrue(page.documenter)
        self.assertEqual(docs.linked_pages(page, source, docs.site_scope(source)), [source + "guide/"])
        self.assertEqual([line["text"] for line in page.excerpts(source, "hash", "date")],
                         ["Solver API", "Find roots with bracketed numerical methods.", "Parameter sweeps",
                          "Repeat a calculation over a parameter grid."])
        self.assertEqual(page.excerpts(source, "hash", "date")[0]["source"], source + "#L5")
        self.assertEqual(docs.stable_pointer("https://owner.github.io/Project/dev/guide/"),
                         source + "guide/")
        self.assertIsNone(docs.normalized("https://127.0.0.1/manual/"))
        self.assertIsNone(docs.normalized("https://username@owner.github.io/Project/stable/"))

    def test_finds_the_manual_target_inside_documentation_badge(self):
        text = "[![Documentation](https://img.shields.io/badge/docs-stable-blue.svg)](https://project.github.io/Project/stable/)"
        self.assertEqual(list(docs.linked_manuals(text)), ["https://project.github.io/Project/stable/"])

    def test_topics_stay_context_only_and_records_keep_original_evidence(self):
        class Cache:
            def fetch(self, url):
                return {"url": url, "final_url": url, "outcome": "retrieved",
                        "fetched_at": "2026-12-13T21:59:00+00:00", "sha256": "digest"}, DOCUMENT.encode()

        origin = "owner/project"
        url = "https://owner.github.io/Project/stable/"
        original = {"source": "https://github.com/owner/project/blob/hash/README.md#L1",
                    "revision": "hash", "text": "A Julia package for solving equations."}
        packet = {"uuid": "fixture", "name": "Project", "attempts": {"readme": "retrieved"},
                  "context": ["Project metadata"], "evidence": [original]}
        enriched, ledger = docs.enrich(packet, {"github": origin, "homepage": None, "jll": False},
                                       {origin: {"kind": "github_metadata", "outcome": "retrieved",
                                                 "topics": ["root-finding"], "homepage": url}}, Cache())
        self.assertEqual(enriched["evidence"][0], original)
        self.assertIn("root-finding", "\n".join(enriched["context"]))
        self.assertTrue(all("root-finding" not in line["text"] for line in enriched["evidence"]))
        self.assertEqual(ledger["added_lines"], len(enriched["evidence"]) - 1)
        self.assertEqual(ledger["attempts"][1]["url"], url)


if __name__ == "__main__":
    unittest.main()
