"""Offline tests for the DocuPost v2 tracking lookup + Certified Mail Record.

Run: python -m unittest discover -s tests
No network, no mail, no ResMan: requests.get and the clock are faked.
"""
import copy
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import run_mo_process as mo  # noqa: E402

TRACKING = "92000000000000000000000001"
LETTER = {
    "id": "letter_111x222", "object": "letter", "status": "accepted",
    "dashboard_id": "111x222",
    "to": {"name": "Jane Doe", "company": None, "address_line1": "1 Main St",
           "address_line2": "Apt. 4", "city": "Orlando", "state": "FL",
           "postal_code": "32811", "country": "US"},
    "from": {"name": "Test <Villas> & Co", "address_line1": "2 Oak Ct",
             "address_line2": None, "city": "Winter Park", "state": "FL",
             "postal_code": "32792"},
    "color": False, "double_sided": False, "mail_class": "usps_first_class",
    "extra_service": "certified", "description": "Unit 12-3 - Jane Doe",
    "page_count": 3, "cost": 12.33, "created_at": "2026-12-24T03:29:06.884Z",
    "delivery": {"status": "preparing", "tracking_number": TRACKING,
                 "send_date": None,
                 "expected_delivery_date": "2027-01-05T21:00:00.000Z", "error": None},
    "error": None,
}


def letter(**delivery):
    d = copy.deepcopy(LETTER)
    d["delivery"].update(delivery)
    return d


class Resp:
    def __init__(self, code, body=None):
        self.status_code, self._body, self.text = code, body, str(body)

    def json(self):
        if self._body is None:
            raise ValueError("not json")
        return self._body


class FakeClock:
    """time.time()/time.sleep() pair, so a 10-minute poll runs instantly."""
    def __init__(self):
        self.now = 0.0

    def time(self):
        return self.now

    def sleep(self, s):
        self.now += s


class WaitForTracking(unittest.TestCase):
    def wait(self, responses, **kw):
        self.clock = FakeClock()
        seq = list(responses)

        def get(url, **kwargs):
            self.last = (url, kwargs)
            r = seq.pop(0) if len(seq) > 1 else seq[0]
            if isinstance(r, Exception):
                raise r
            return r

        with mock.patch("requests.get", side_effect=get) as self.get, \
                mock.patch.object(mo.time, "time", self.clock.time), \
                mock.patch.object(mo.time, "sleep", self.clock.sleep), \
                mock.patch.object(mo, "log"):
            return mo.wait_for_docupost_tracking("111x222", "tok", **kw)

    def test_returns_letter_and_sends_token_in_header_only(self):
        d = self.wait([Resp(200, letter())])
        self.assertEqual(d["delivery"]["tracking_number"], TRACKING)
        url, kwargs = self.last
        self.assertEqual(url, "https://api.docupost.com/v2/letters/letter_111x222")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer tok")
        self.assertNotIn("tok", url)

    def test_keeps_polling_past_missing_and_pending(self):
        no_delivery = copy.deepcopy(LETTER)
        no_delivery.pop("delivery")
        d = self.wait([Resp(200, no_delivery), Resp(200, letter(tracking_number=None)),
                       Resp(200, letter(tracking_number="PENDING")), Resp(200, letter())])
        self.assertEqual(d["delivery"]["tracking_number"], TRACKING)
        self.assertEqual(self.get.call_count, 4)

    def test_retries_transient_errors(self):
        import requests
        d = self.wait([Resp(503), requests.ConnectionError("x"), Resp(429),
                       Resp(404, {}), Resp(200), Resp(200, letter())])
        self.assertEqual(d["delivery"]["tracking_number"], TRACKING)

    def test_bad_token_fails_at_once(self):
        with self.assertRaisesRegex(RuntimeError, "DOCUPOST_TOKEN"):
            self.wait([Resp(401, {})])
        self.assertEqual(self.get.call_count, 1)

    def test_failed_or_canceled_letter_fails_at_once(self):
        for status in ("failed", "canceled"):
            bad = letter()
            bad.update(status=status, error={"code": "invalid_request", "message": "bad pdf"})
            with self.subTest(status), self.assertRaisesRegex(RuntimeError, status):
                self.wait([Resp(200, bad)])
            self.assertEqual(self.get.call_count, 1)

    def test_timeout_names_letter_and_how_to_resume(self):
        with self.assertRaisesRegex(RuntimeError, r"111x222[\s\S]*docupost\.letterId"):
            self.wait([Resp(200, letter(tracking_number=None))], poll_seconds=60)
        self.assertGreaterEqual(self.clock.now, 60)
        self.assertLess(self.clock.now, 90)


class LetterMatchesResident(unittest.TestCase):
    def test_same_person_passes(self):
        mo.check_letter_recipient(LETTER, "  jane   DOE ")

    def test_docupost_40_char_name_limit(self):
        d = copy.deepcopy(LETTER)
        full = "Maximiliana Alexandria Montgomery-Featherstone"
        d["to"]["name"] = full[:40]
        mo.check_letter_recipient(d, full)

    def test_other_person_is_refused(self):
        with self.assertRaisesRegex(RuntimeError, "Jane Doe"):
            mo.check_letter_recipient(LETTER, "John Smith")

    def test_blank_resident_is_refused(self):
        with self.assertRaises(RuntimeError):
            mo.check_letter_recipient(LETTER, "")


class RecordHtml(unittest.TestCase):
    def html(self, d=LETTER):
        return mo.build_mail_record_html(
            d, resident_name="Jane Doe", unit="12-3", property_name="Test <Villas> & Co",
            document_name="Move Out Docs - Unit 12-3.pdf",
            now=datetime(2026, 12, 29, 12, 19, tzinfo=timezone.utc))

    def test_has_the_record_details(self):
        h = self.html()
        for want in (TRACKING, "Jane Doe, Unit 12-3", "Apt. 4", "Orlando, FL 32811", "$12.33",
                     "111x222", "Preparing", "Certified Mail", "January 5, 2027",
                     "Move Out Docs - Unit 12-3.pdf", "3, black and white, single-sided"):
            self.assertIn(want, h)

    def test_times_are_florida_time(self):
        h = self.html()
        self.assertIn("December 23, 2026, 10:29 PM ET", h)
        self.assertIn("Created December 29, 2026, 7:19 AM ET", h)

    def test_missing_send_date_row_is_left_out(self):
        self.assertNotIn("Send date", self.html())
        self.assertIn("Send date", self.html(letter(send_date="2026-12-24T17:00:00Z")))

    def test_escapes_html_and_omits_removed_footer(self):
        h = self.html()
        self.assertIn("Test &lt;Villas&gt; &amp; Co", h)
        self.assertNotIn("<Villas>", h)
        self.assertNotIn("not a USPS document", h)
        self.assertNotIn("usps.com.", h)


class RecordPdf(unittest.TestCase):
    def test_one_page_pdf_with_tracking_even_from_a_headed_run(self):
        from playwright.sync_api import sync_playwright
        from pypdf import PdfReader
        with tempfile.TemporaryDirectory() as t, sync_playwright() as pw:
            out = mo.write_mail_record_pdf(
                pw, LETTER, Path(t) / "sub", resident_name="Jane Doe", unit="12-3",
                property_name="Test Villas", document_name="x.pdf")
            self.assertEqual(out.name, "MO Docs - Mail Certification.pdf")
            r = PdfReader(str(out))
            self.assertEqual(len(r.pages), 1)
            self.assertIn(TRACKING, r.pages[0].extract_text())
            r.stream.close()


class NoDashboardLogin(unittest.TestCase):
    def test_login_code_and_secrets_are_gone(self):
        root = Path(mo.__file__).parent
        for f in ("run_mo_process.py", ".github/workflows/mo-process.yml", ".env.example"):
            t = (root / f).read_text(encoding="utf-8")
            for gone in ("DOCUPOST_WEB_USER", "DOCUPOST_WEB_PASS", "app.docupost.com/login"):
                self.assertNotIn(gone, t, f)


if __name__ == "__main__":
    unittest.main()
