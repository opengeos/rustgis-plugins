"""Tool folder parameters in RustGIS 0.11."""

import unittest

import build


class FolderTests(unittest.TestCase):
    def test_folder_requires_process_and_files(self):
        for runtime, permissions, extra, valid in (
            ("process", ["files"], {}, True),
            ("wasm", ["files"], {}, False),
            ("process", [], {}, False),
            ("process", ["files"], {"mode": "save"}, False),
            ("process", ["files"], {"mode": "path"}, False),
            ("process", ["files"], {"kind": "unknown"}, False),
        ):
            with self.subTest(runtime=runtime, permissions=permissions, extra=extra):
                build.problems.clear()
                param = {"name": "output", "kind": "folder", "label": "Output folder", **extra}
                build.check_manifest({
                    "id": "test", "name": "Test", "version": "1.0", "runtime": runtime,
                    "permissions": permissions,
                    "tools": [{"id": "demo", "name": "Demo", "params": [param]}],
                }, "test")
                self.assertEqual(not build.problems, valid, build.problems)
        build.problems.clear()

