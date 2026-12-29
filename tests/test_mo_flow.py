"""Offline tests for the delivery half of run(): letter, then email, then done.

Run: python -m unittest discover -s tests
Every ResMan / Docupost call is faked. Nothing is mailed, uploaded or sent.
"""
import contextlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import run_mo_process as mo  # noqa: E402

PROPERTY = "Test Villas"


class DeliveryFlow(unittest.TestCase):
    def run_flow(self, payload=None, send=True, letter=None, comm_ok=True):
        """Run mo.run() with fakes; self.calls records the delivery steps in order."""
        self.calls = calls = []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        packet = Path(tmp.name) / "Move Out Docs - Unit 12-3.pdf"
        packet.write_bytes(b"%PDF-")
        letter = letter or {"letterId": "111x222", "cost": 12.33}

        def step(name, ret=None):
            def f(*a, **k):
                calls.append(name)
                if isinstance(ret, Exception):
                    raise ret
                return ret
            return f

        fakes = {
            "sync_playwright": mock.MagicMock(), "log": mock.Mock(), "login": mock.Mock(),
            "install_pendo_killer": mock.Mock(),
            "open_move_out_rec": mock.Mock(return_value={"oid": "OID", "propertySignals": {"proid": "PID"}}),
            "resolve_property": mock.Mock(return_value=(PROPERTY, {"proid": "PID"}, {"proid": "PID"})),
            "pick_effective_mor_date": mock.Mock(return_value="12/29/2026"),
            "fill_mor_date": mock.Mock(), "add_charge": mock.Mock(),
            "capture_mor_totals": mock.Mock(return_value={}),
            "approve_mor": step("approve"),
            "resident_name_from_page": mock.Mock(return_value="Jane Doe"),
            "unit_number_from_page": mock.Mock(return_value="12-3"),
            "resident_email_from_page": mock.Mock(return_value="jane@example.com"),
            "get_forwarding_address": mock.Mock(return_value={"street": "1 Main St", "city": "Orlando", "state": "FL", "zip": "32811"}),
            "generate_claim_form": mock.Mock(return_value=packet),
            "download_fas_pdf": mock.Mock(return_value=packet),
            "merge_claim_and_fas_to_pdf": mock.Mock(return_value=packet),
            "_maybe_send_docupost": step("mail letter", letter),
            "upload_document_via_api": step("upload", {"documentId": "DOC"}),
            "open_send_email_dialog": mock.Mock(), "set_from": mock.Mock(), "apply_template": mock.Mock(),
            "attach_via_computer": step("attach", [{"name": packet.name}]),
            "click_send": step("send email"),
            "verify_via_comm_log": mock.Mock(return_value={"verified": comm_ok, "row": "row", "opened": True}),
        }
        body = {"leaseUrl": "https://example.test/#/Residents/Detail/x",
                "charges": [{"description": "Cleaning", "amount": 100}], "outputDir": tmp.name}
        body.update(payload or {})
        no_net = AssertionError("the flow must not call the network after mailing")
        with contextlib.ExitStack() as s:
            for name, fake in fakes.items():
                s.enter_context(mock.patch.object(mo, name, fake))
            s.enter_context(mock.patch("requests.get", side_effect=no_net))
            s.enter_context(mock.patch("requests.post", side_effect=no_net))
            s.enter_context(mock.patch.object(mo.time, "sleep", side_effect=AssertionError("no waiting")))
            return mo.run(body, send=send, headless=True)

    def test_mails_the_letter_then_emails_the_packet_and_stops(self):
        r = self.run_flow()
        self.assertEqual(self.calls, ["approve", "mail letter", "attach", "send email"])
        self.assertEqual(r["status"], "sent")
        self.assertTrue(r["email"]["commLogVerified"])

    def test_result_keeps_letter_id_and_the_shape_n8n_reads(self):
        dp = self.run_flow()["docupost"]
        self.assertEqual((dp["letterId"], dp["cost"]), ("111x222", 12.33))
        self.assertEqual(dp["certification"], {"uploaded": False, "path": None, "documentId": None,
                                               "tracking": None, "error": None})

    def test_no_email_when_the_letter_was_not_mailed(self):
        for bad in ({"skipped": "no_docupost_token"}, RuntimeError("HTTP 500")):
            with self.subTest(bad), self.assertRaisesRegex(RuntimeError, "Refusing to report success"):
                self.run_flow(letter=bad)
            self.assertEqual(self.calls, ["approve", "mail letter"])

    def test_existing_letter_id_is_never_mailed_again(self):
        r = self.run_flow({"docupost": {"letterId": "999x888"}})
        self.assertEqual(self.calls, ["approve", "attach", "send email"])
        self.assertEqual(r["docupost"]["letterId"], "999x888")

    def test_unconfirmed_email_is_an_error(self):
        with self.assertRaisesRegex(RuntimeError, "Communication Log"):
            self.run_flow(comm_ok=False)

    def test_packet_is_filed_in_resman_when_no_email_goes_out(self):
        for kw in ({"payload": {"email": {"enabled": False}}}, {"send": False}):
            with self.subTest(kw):
                r = self.run_flow(**kw)
                self.assertEqual(self.calls, ["approve", "mail letter", "upload"])
                self.assertEqual((r["status"], r["docs"]["combinedPdfDocumentId"]), ("parked", "DOC"))


class NoDashboardLogin(unittest.TestCase):
    def test_login_code_and_secrets_are_gone(self):
        root = Path(mo.__file__).parent
        for f in ("run_mo_process.py", ".github/workflows/mo-process.yml", ".env.example"):
            t = (root / f).read_text(encoding="utf-8")
            for gone in ("DOCUPOST_WEB_USER", "DOCUPOST_WEB_PASS", "app.docupost.com/login"):
                self.assertNotIn(gone, t, f)


if __name__ == "__main__":
    unittest.main()
