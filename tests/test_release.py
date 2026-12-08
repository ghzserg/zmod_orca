from pathlib import Path
import tempfile
import unittest

from scripts.build_release import build_release


class ReleaseTests(unittest.TestCase):
    def test_version_from_tag(self):
        source = Path(__file__).resolve().parents[1] / "zmod_orca_any.py"
        original = source.read_bytes()
        with tempfile.TemporaryDirectory() as directory:
            for tag in ("v0.1.2", "v2.10.34"):
                with self.subTest(tag=tag):
                    target = build_release(tag, directory)
                    self.assertEqual(target.name, "zmod_orca_any.py")
                    text = target.read_text(encoding="utf-8")
                    version = tag[1:]
                    self.assertIn(f'# version = "{version}"\n', text)
                    self.assertIn(f'\nVERSION = "{version}"\n', text)
                    compile(text, str(target), "exec")
        self.assertEqual(source.read_bytes(), original)

    def test_invalid_tags(self):
        with tempfile.TemporaryDirectory() as directory:
            for tag in ("0.1.2", "v1.2", "v01.2.3", "v1.2.3-beta", "v1.2.3/extra", "v1.2.3\n"):
                with self.subTest(tag=tag), self.assertRaises(ValueError):
                    build_release(tag, directory)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_source_cannot_be_overwritten(self):
        with self.assertRaises(ValueError):
            build_release("v1.2.3", Path(__file__).resolve().parents[1])
