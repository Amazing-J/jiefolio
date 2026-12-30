import unittest
from scripts.check_oss_hygiene import inspect_blob, inspect_text


class Gate(unittest.TestCase):
    def test_negative_content(self):
        bad = [
            "/" + "Users" + "/demo/file",
            "/" + "home" + "/demo/something",
            ".".join(map(str, (203, 0, 113, 9))),
            "https" + chr(58) + "//unexpected." + "invalid",
            "ghp" + "_" + "x" * 30,
            "secret" + "@mail." + "invalid",
            "API_KEY=" + chr(97) * 24,
            "ssh_host=" + chr(97) * 8,
            "I" + "C" + chr(80) + "备123",
            "import " + "cloud_" + "backup",
            "-----BE" + "GIN PRIVATE" + " KEY-----",
            "data" + chr(0),
            "https" + chr(58) + "//user:pass@localhost",
            ":".join(("2001", "db8", "", "42")),
            "password" + " = " + chr(34) + "x" * 16 + chr(34),
        ]
        for i, value in enumerate(bad):
            with self.subTest(case=i):
                self.assertTrue(inspect_text(value))

    def test_paths_and_permissions(self):
        for path in (
            "nested/book.db-wal",
            "keys/session.pem",
            "notes.txt",
            "secret.key",
            "data/file",
            "research/report",
        ):
            self.assertTrue(inspect_blob(path, "100644", b"clean"))
        for mode in ("120000", "100755", "160000"):
            self.assertTrue(inspect_blob("README.md", mode, b"clean"))
        self.assertIsNone(inspect_blob("README.md", "100644", b"https://example.invalid/a"))
