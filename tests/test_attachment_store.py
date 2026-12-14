"""Tests for attachment_store: private staging with atomic, safe publish.

Everything runs offline inside throwaway TemporaryDirectory sandboxes
(resolved, so ancestor symlink quirks of platform temp paths drop out).
"""

import os
import pathlib
import stat
import tempfile
import unittest

import attachment_store


class Sandbox(unittest.TestCase):
    """Base case handing every test a private directory."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self._tmp.name).resolve()
        self.addCleanup(self._tmp.cleanup)

    def entries(self, where=None):
        return sorted(p.name for p in (where or self.dir).iterdir())

    def stage(self, filename):
        return attachment_store.staged_attachment(self.dir, filename)


class PublishSuccessTest(Sandbox):
    def test_written_bytes_become_visible_under_sanitized_name(self):
        with self.stage("report.pdf") as (stream, publish):
            self.assertEqual(stream.mode, "wb")
            stream.write(b"PDFBYTES")
            final = publish()
        self.assertIsInstance(final, pathlib.Path)
        self.assertEqual(final.parent, self.dir)
        self.assertEqual(final.name, "report.pdf")
        self.assertEqual(final.read_bytes(), b"PDFBYTES")
        self.assertEqual(self.entries(), ["report.pdf"])
        self.assertTrue(final.is_file())
        self.assertFalse(final.is_symlink())
        mode = stat.S_IMODE(final.stat().st_mode)
        self.assertEqual(mode, 0o600)  # private, no executable bits
        self.assertTrue(stream.closed)

    def test_directory_may_be_given_as_str(self):
        with attachment_store.staged_attachment(str(self.dir), "a.txt") as (s, pub):
            s.write(b"x")
            final = pub()
        self.assertEqual(final, self.dir / "a.txt")
        self.assertEqual(final.read_bytes(), b"x")

    def test_missing_target_and_parent_directories_are_created_0700(self):
        target = self.dir / "deep" / "nested" / "store"
        with attachment_store.staged_attachment(target, "f.bin") as (s, pub):
            s.write(b"new dir")
            final = pub()
        self.assertEqual(final, target / "f.bin")
        self.assertEqual(final.read_bytes(), b"new dir")
        for made in (self.dir / "deep", self.dir / "deep" / "nested", target):
            self.assertTrue(made.is_dir())
            self.assertEqual(stat.S_IMODE(made.stat().st_mode), 0o700)

    def test_publish_is_idempotent(self):
        with self.stage("a.bin") as (stream, publish):
            stream.write(b"once")
            self.assertEqual(publish(), publish())
            self.assertEqual((self.dir / "a.bin").read_bytes(), b"once")
        self.assertEqual(self.entries(), ["a.bin"])

    def test_unicode_filename_survives_sanitization(self):
        with self.stage("документ.txt") as (stream, publish):
            stream.write(b"unicode")
            final = publish()
        self.assertEqual(final.name, "документ.txt")
        self.assertEqual(final.read_bytes(), b"unicode")


class UnsafeFilenameTest(Sandbox):
    def test_path_traversal_reduces_to_a_single_basename(self):
        cases = {
            "../../../secrets.txt": "secrets.txt",
            "/photos/photo.jpg": "photo.jpg",
            "C:\\Users\\x\\evil.txt": "evil.txt",
            "sub/../ok.txt": "ok.txt",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                with self.stage(raw) as (stream, publish):
                    stream.write(b"s")
                    self.assertEqual(publish().name, expected)
        self.assertEqual(self.entries(), sorted(set(cases.values())))

    def test_dot_only_or_blank_names_fail_closed(self):
        for raw in ("", ".", "..", "....", "/", "   ", "../.."):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    with self.stage(raw):
                        pass
                self.assertEqual(self.entries(), [])

    def test_control_characters_are_replaced_and_edges_stripped(self):
        cases = [
            ("re\x00port\tv2.pdf", "re_port_v2.pdf"),
            (".hidden.txt", "hidden.txt"),
            ("x.pdf. ", "x.pdf"),
            ("no\\slash.txt", "slash.txt"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                with self.stage(raw) as (stream, publish):
                    stream.write(b"s")
                    self.assertEqual(publish().name, expected)

    def test_overlong_name_is_truncated_with_extension_kept(self):
        with self.stage("a" * 300 + ".txt") as (stream, publish):
            stream.write(b"s")
            final = publish()
        self.assertLessEqual(len(final.name), 96)
        self.assertTrue(final.name.endswith(".txt"))
        self.assertEqual(final.read_bytes(), b"s")

    def test_multibyte_name_fits_filesystem_byte_limit(self):
        with self.stage("🌲" * 130 + ".txt") as (stream, publish):
            stream.write(b"data")
            path = publish()
        self.assertLessEqual(len(os.fsencode(path.name)), 255)
        self.assertEqual(path.suffix, ".txt")

    def test_filename_must_be_a_string(self):
        with self.assertRaises(TypeError):
            with attachment_store.staged_attachment(self.dir, 42):
                pass
        self.assertEqual(self.entries(), [])


class NameConflictTest(Sandbox):
    def test_existing_file_is_never_overwritten(self):
        (self.dir / "data.bin").write_bytes(b"OLD")
        with self.stage("data.bin") as (stream, publish):
            stream.write(b"NEW")
            final = publish()
        self.assertEqual(final.name, "data_2.bin")
        self.assertEqual(final.read_bytes(), b"NEW")
        self.assertEqual((self.dir / "data.bin").read_bytes(), b"OLD")

    def test_conflict_without_extension_gets_plain_suffix(self):
        (self.dir / "notes").write_bytes(b"OLD")
        with self.stage("notes") as (stream, publish):
            stream.write(b"NEW")
            final = publish()
        self.assertEqual(final.name, "notes_2")
        self.assertEqual(final.read_bytes(), b"NEW")
        self.assertEqual((self.dir / "notes").read_bytes(), b"OLD")

    def test_repeated_conflicts_get_fresh_names(self):
        for expected in ("data.bin", "data_2.bin", "data_3.bin"):
            with self.stage("data.bin") as (stream, publish):
                stream.write(expected.encode())
                self.assertEqual(publish().name, expected)
        self.assertEqual((self.dir / "data.bin").read_bytes(), b"data.bin")

    def test_conflicting_symlink_is_never_followed_or_clobbered(self):
        target = self.dir / "target.txt"
        target.write_bytes(b"TARGET")
        os.symlink("target.txt", self.dir / "data.bin")
        with self.stage("data.bin") as (stream, publish):
            stream.write(b"MINE")
            final = publish()
        self.assertEqual(final.name, "data_2.bin")
        self.assertFalse(final.is_symlink())
        self.assertEqual(final.read_bytes(), b"MINE")
        self.assertTrue((self.dir / "data.bin").is_symlink())
        self.assertEqual(target.read_bytes(), b"TARGET")

    def test_simultaneous_stages_of_one_name_publish_distinct_files(self):
        with self.stage("same.txt") as (a, pa), self.stage("same.txt") as (b, pb):
            a.write(b"AAA")
            b.write(b"BBB")
            first, second = pa(), pb()
        self.assertNotEqual(first.name, second.name)
        self.assertEqual(sorted((first.read_bytes(), second.read_bytes())), [b"AAA", b"BBB"])


class UnsafeDirectoryTest(Sandbox):
    def test_symlinked_directory_is_rejected(self):
        real = self.dir / "real"
        real.mkdir()
        link = self.dir / "link"
        os.symlink(real, link)
        with self.assertRaises(OSError):
            with attachment_store.staged_attachment(link, "x.txt"):
                pass
        self.assertEqual(self.entries(real), [])

    def test_symlinked_ancestor_is_rejected(self):
        real = self.dir / "real"
        real.mkdir()
        link = self.dir / "link"
        os.symlink(real, link)
        with self.assertRaises(OSError):
            with attachment_store.staged_attachment(link / "sub", "x.txt"):
                pass
        self.assertEqual(self.entries(real), [])
        self.assertTrue(link.is_symlink())

    def test_publish_rejects_a_swapped_directory_and_discards_staged_bytes(self):
        store = self.dir / "store"
        store.mkdir()
        decoy = self.dir / "decoy"
        decoy.mkdir()
        with attachment_store.staged_attachment(store, "pin.txt") as (stream, publish):
            stream.write(b"PINNED")
            os.rename(store, self.dir / "moved")
            os.symlink(decoy, store)
            with self.assertRaises(OSError):
                publish()
        self.assertEqual(self.entries(self.dir / "moved"), [])
        self.assertEqual(self.entries(decoy), [])


class CleanupTest(Sandbox):
    def test_exception_in_block_cleans_up_and_publishes_nothing(self):
        with self.assertRaises(ZeroDivisionError):
            with self.stage("boom.txt") as (stream, _publish):
                stream.write(b"partial")
                1 / 0
        self.assertEqual(self.entries(), [])

    def test_early_return_discards_the_staged_bytes(self):
        def worker():
            with self.stage("ret.txt") as (stream, _publish):
                stream.write(b"x")
                return
        worker()
        self.assertEqual(self.entries(), [])

    def test_block_without_publish_discards_the_staged_bytes(self):
        with self.stage("gone.txt") as (stream, publish):
            stream.write(b"never")
        self.assertEqual(self.entries(), [])
        self.assertTrue(stream.closed)

    def test_publish_after_exit_fails_closed(self):
        captured = None
        with self.stage("late.txt") as (stream, publish):
            stream.write(b"x")
            captured = publish
        with self.assertRaises(RuntimeError):
            captured()
        self.assertEqual(self.entries(), [])

    def test_publish_after_caller_closed_the_stream_fails_closed(self):
        with self.stage("closed.txt") as (stream, publish):
            stream.write(b"x")
            stream.close()
            with self.assertRaises(RuntimeError):
                publish()
        self.assertEqual(self.entries(), [])


if __name__ == "__main__":
    unittest.main()
