import unittest

from superindividual.node import memory
from superindividual.node_context import shared_archive


class SharedArchiveTests(unittest.TestCase):
    def test_only_explicit_shared_user_text_with_original_time_and_path(self):
        def event(content, **fields):
            return dict(content=content, occurred_at=0, path="9.1", **fields)
        archive = shared_archive([
            event("hidden", privacy="owner"), event("unspecified"),
            event("relay", privacy="shared", peer=True),
            event("first", privacy="shared"),
            event("second\nline", privacy="shared"),
        ], 1000)
        self.assertEqual(archive.splitlines()[1:], [
            '1970-01-01T08:00 9.1 "first"',
            '1970-01-01T08:00 9.1 "second\\nline"',
        ])

    def test_notes_span_pages_without_losing_documents(self):
        notes = {}
        for i in range(260):
            _, change = memory("write", {"path": f"tasks/{i:03}", "text": str(i)}, notes)
            notes.update([change])
        offset, paths = 0, []
        while offset is not None:
            page, _ = memory("list", {"prefix": "tasks", "offset": offset}, notes)
            self.assertLessEqual(len(page["paths"]), 128)
            paths.extend(page["paths"])
            offset = page.get("next")
        self.assertEqual(paths, sorted(notes))
