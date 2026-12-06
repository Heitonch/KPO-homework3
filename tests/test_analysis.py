import io
import unittest
import zipfile

from analyzer.main import inspect_project


class ProjectInspectionTests(unittest.TestCase):
    def make_zip(self, files):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for name, content in files.items():
                archive.writestr(name, content)
        return buffer.getvalue()

    def test_empty_file_is_rejected(self):
        success, details = inspect_project("empty.zip", b"")
        self.assertFalse(success)
        self.assertIn("0 байт", details[0])

    def test_corrupted_zip_is_rejected(self):
        success, details = inspect_project("project.zip", b"not a zip")
        self.assertFalse(success)
        self.assertIn("корректным ZIP", details[0])

    def test_readme_only_archive_is_rejected(self):
        content = self.make_zip({"README.md": "Project description"})
        success, details = inspect_project("project.zip", content)
        self.assertFalse(success)
        self.assertTrue(any("только документацию" in item for item in details))

    def test_project_with_source_and_entry_point_passes(self):
        content = self.make_zip({"main.py": "print('hello')", "README.md": "Demo"})
        success, details = inspect_project("project.zip", content)
        self.assertTrue(success)
        self.assertTrue(any("точка входа" in item.lower() for item in details))

    def test_project_without_entry_point_fails(self):
        content = self.make_zip({"helpers.py": "def helper(): pass"})
        success, details = inspect_project("project.zip", content)
        self.assertFalse(success)
        self.assertTrue(any("Не найдена типичная точка входа" in item for item in details))

    def test_single_source_file_is_accepted(self):
        success, details = inspect_project("main.py", b"print('hello')")
        self.assertTrue(success)
        self.assertTrue(any("исходные файлы" in item.lower() for item in details))


if __name__ == "__main__":
    unittest.main()
