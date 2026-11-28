# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

"""Non-regression tests for ``File.get_site_url_prefix()`` compatibility.

``suite`` declares ``frappe>=16.0.0,<18.0.0``, but only Frappe branches after 16.61.0
define ``File.get_site_url_prefix()``. The Drive override called it directly, so every
framework ``File`` insert on a supported-but-older line — attachment uploads and Print
Format previews included — died with ``AttributeError``. See frappe/suite#1223.
"""

import unittest
from pathlib import Path
from unittest.mock import patch

import frappe
from frappe.core.doctype.file.file import File as FrappeFile
from frappe.tests import IntegrationTestCase
from frappe.utils import get_bench_path

from suite.tests.utils import ensure_user

OWNER = "drive-url-compat-owner@example.com"
OTHER_USER = "drive-url-compat-other@example.com"
SITE_URL = "https://erp.solvec.test"


def private_files_dir():
    """Absolute dir holding this site's private blobs (the site dir is relative to the bench)."""
    return Path(get_bench_path()) / "sites" / frappe.local.site / "private" / "files"


def private_blobs():
    return {path.name for path in private_files_dir().iterdir() if path.is_file()}


class TestGetSiteUrlPrefix(unittest.TestCase):
    """The shim computes the framework's value and steps aside when the framework has one."""

    def make_file(self, file_url):
        doc = frappe.new_doc("File")
        doc.file_url = file_url
        return doc

    def test_prefix_is_the_site_url_only_when_the_file_url_starts_with_it(self):
        with patch("suite.drive.overrides.file.get_url", return_value=SITE_URL):
            self.assertEqual(
                self.make_file(f"{SITE_URL}/private/files/report.pdf").get_site_url_prefix(),
                SITE_URL,
            )
            self.assertEqual(self.make_file("/private/files/report.pdf").get_site_url_prefix(), "")
            # a lookalike host must not be stripped
            self.assertEqual(
                self.make_file(f"{SITE_URL}-evil.test/private/files/report.pdf").get_site_url_prefix(),
                "",
            )

    def test_prefix_defers_to_the_framework_when_it_defines_the_method(self):
        with patch.object(
            FrappeFile, "get_site_url_prefix", return_value="framework", create=True
        ) as parent:
            self.assertEqual(self.make_file("/private/files/report.pdf").get_site_url_prefix(), "framework")
            parent.assert_called_once()


class TestFileUrlCompatibility(IntegrationTestCase):
    """The failing chains: uploads (attach, preview) and the guard around ``..``."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        ensure_user(OWNER)
        ensure_user(OTHER_USER)
        cls.blobs_before = private_blobs()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        # Roll back first: only then can a blob be called an orphan rather than a live
        # upload. Framework uploads write the blob twice (save_file, then File.before_insert
        # re-hashes it under a suffixed name), and a test transaction owns neither.
        frappe.db.rollback()
        for name in private_blobs() - cls.blobs_before:
            if frappe.db.exists("File", {"file_url": f"/private/files/{name}"}):
                continue
            (private_files_dir() / name).unlink(missing_ok=True)

    def make_private_file(self, file_name):
        """Store a private file exactly the way framework uploads and previews do."""
        from frappe.utils.file_manager import save_file

        # unique content per call: identical uploads are deduplicated onto one blob
        content = f"t53ad419b compat probe {frappe.generate_hash()}\n".encode()
        return save_file(file_name, content, None, None, is_private=1)

    def test_private_file_upload_succeeds(self):
        file = self.make_private_file("t53ad419b-upload.txt")

        self.assertTrue(file.file_url.startswith("/private/files/"), file.file_url)
        self.assertEqual(frappe.db.get_value("File", file.name, "is_private"), 1)
        self.assertTrue((private_files_dir() / Path(file.file_url).name).exists(), file.file_url)

    def test_a_second_row_for_someone_elses_private_file_is_denied(self):
        with self.set_user(OWNER):
            held = self.make_private_file("t53ad419b-held.txt")

        copy = frappe.get_doc(
            {
                "doctype": "File",
                "file_name": "t53ad419b-copy.txt",
                "file_url": held.file_url,
                "is_private": 1,
            }
        )
        # the attach-an-existing-file path: reuse the blob, don't re-read it
        copy.flags.copy_from_existing_file = True

        with self.set_user(OTHER_USER), self.assertRaises(frappe.PermissionError):
            copy.insert()

    def test_dot_dot_url_is_refused(self):
        # the whole insert path rejects it (the framework's own normalisation fires first)
        with self.assertRaises(frappe.ValidationError):
            frappe.get_doc(
                {
                    "doctype": "File",
                    "file_name": "t53ad419b-dotdot.txt",
                    "file_url": "/private/files/../private/files/t53ad419b-dotdot.txt",
                    "is_private": 1,
                }
            ).insert()

        # and Drive's own guard refuses it even when the framework's normalisation is skipped
        doc = frappe.new_doc("File")
        doc.file_url = "/private/files/../private/files/t53ad419b-dotdot.txt"
        doc.is_private = 1
        with self.assertRaises(frappe.ValidationError):
            doc.validate_private_file_access()

    def test_print_format_preview_is_generated(self):
        from frappe.printing.doctype.print_format.print_format import (
            generate_preview,
            printable_sample,
        )

        chosen = None
        for row in frappe.get_all(
            "Print Format",
            filters={"doc_type": ("!=", "")},
            fields=["name", "doc_type", "preview_image"],
            limit=60,
        ):
            # never touch a format that already owns a preview blob
            if row.preview_image:
                continue
            try:
                sample = printable_sample(row.doc_type)
            except Exception:
                sample = None
            if not sample:
                continue
            chosen = row
            break
        if not chosen:
            self.skipTest("no print format with a printable sample and no preview on this site")

        url = generate_preview(chosen.name)

        self.assertTrue(url, "generate_preview returned no image")
        self.assertTrue(url.startswith("/private/files/pf-preview-"), url)
        preview = frappe.db.get_value(
            "File",
            {"file_url": url, "attached_to_doctype": "Print Format", "attached_to_name": chosen.name},
            "name",
        )
        self.assertTrue(preview, "the preview File row was not stored")
