import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import Group
from django.test import TestCase
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from api.clearance.models import ClearanceRequirement, ClearanceType, StudentClearance, StudentClearanceItem
from api.institutes.models import Institute
from api.integrations.services import compute_hmac_sha256, ingest_drop_folder, mask_student_id
from api.programs.models import Program
from api.schools.models import School
from api.students.models import Student
from api.users.models import User


class IntegrationSecurityAndFunctionalTests(TestCase):
    client_class = APIClient
    
    def setUp(self):
        self.school = School.objects.create(
            school_name="Davao del Norte State College",
            short_name="DNSC",
            location="Panabo City, Davao del Norte",
        )
        self.institute = Institute.objects.create(
            school=self.school,
            institute_name="Institute of Computing",
            acronym="IC",
        )
        self.program = Program.objects.create(
            institute=self.institute,
            name="BS Information Technology",
            acronym="BSIT",
        )

        self.admin_user = User.objects.create_user(username="test_admin", email="admin@dnsc.edu.ph", password="password123")
        self.student_user = User.objects.create_user(username="test_student", email="stud@dnsc.edu.ph", password="password123")
        self.student = Student.objects.create(
            s_studentID="202400633",
            program=self.program,
            user=self.student_user,
            s_fname="Froyd",
            s_lname="Carbajosa",
            s_lvl=3,
        )

        self.role_group = Group.objects.create(name="Librarian")
        self.ctype = ClearanceType.objects.create(
            institute=self.institute,
            name="1st Sem Clearance",
            academic_year="2026-2027",
            semester="1st Semester",
            target_year_levels=[1, 2, 3, 4],
        )
        self.req = ClearanceRequirement.objects.create(
            clearance_type=self.ctype,
            name="Library",
            authorizing_role=self.role_group,
            order_sequence=1,
        )
        self.clearance = StudentClearance.objects.create(student=self.student, clearance_type=self.ctype)
        self.item = StudentClearanceItem.objects.create(student_clearance=self.clearance, requirement=self.req)

    def _auth_as(self, user):
        token = str(AccessToken.for_user(user))
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def test_01_sql_injection_in_student_id_rejected(self):
        resp = self.client.get("/api/v1/integrations/mock-registrar/202400633' OR '1'='1/")
        self.assertEqual(resp.status_code, 400)

    def test_02_sql_injection_in_registrar_sync_payload_rejected(self):
        self._auth_as(self.admin_user)
        resp = self.client.post("/api/v1/integrations/registrar-sync/", {"student_id": "202400633; DROP TABLE students;--"}, format="json")
        self.assertEqual(resp.status_code, 400)

    def test_03_invalid_date_format_in_deadline_check_rejected(self):
        resp = self.client.get("/api/v1/integrations/deadline-check/?start_date=2026-12-23' UNION SELECT 1--")
        self.assertEqual(resp.status_code, 400)

    def test_04_disallowed_country_code_rejected(self):
        resp = self.client.get("/api/v1/integrations/deadline-check/?start_date=2026-12-23&country_code=XX")
        self.assertEqual(resp.status_code, 400)

    def test_05_out_of_range_business_days_rejected(self):
        resp = self.client.get("/api/v1/integrations/deadline-check/?start_date=2026-12-23&business_days=999")
        self.assertEqual(resp.status_code, 400)

    def test_06_unauthenticated_registrar_sync_rejected_401(self):
        resp = self.client.post("/api/v1/integrations/registrar-sync/", {"student_id": "202400633"}, format="json")
        self.assertEqual(resp.status_code, 401)

    def test_07_expired_jwt_token_rejected_401(self):
        token = AccessToken.for_user(self.admin_user)
        token.set_exp(lifetime=-timedelta(minutes=5))
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {str(token)}")
        resp = self.client.post("/api/v1/integrations/registrar-sync/", {"student_id": "202400633"}, format="json")
        self.assertEqual(resp.status_code, 401)

    def test_08_unauthenticated_ingest_holds_rejected_401(self):
        resp = self.client.post("/api/v1/integrations/ingest-holds/")
        self.assertEqual(resp.status_code, 401)

    def test_09_unauthenticated_daily_hold_summary_rejected_401(self):
        resp = self.client.get("/api/v1/integrations/daily-hold-summary/")
        self.assertEqual(resp.status_code, 401)

    def test_10_valid_hmac_signed_csv_ingested_and_archived(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            inc = base / "incoming"
            inc.mkdir()
            csv_file = inc / "valid_holds.csv"
            content = b"student_id,requirement,status,amount_due,remarks\n202400633,Library,hold,150.00,Overdue book\n"
            csv_file.write_bytes(content)
            csv_file.with_suffix(".csv.sig").write_text(compute_hmac_sha256(content), encoding="utf-8")

            res = ingest_drop_folder(base)
            self.assertEqual(res["files_processed"], 1)
            self.assertEqual(res["items_updated"], 1)

    def test_11_tampered_hmac_file_rejected_to_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            inc = base / "incoming"
            inc.mkdir()
            csv_file = inc / "tampered.csv"
            original = b"student_id,requirement,status,amount_due,remarks\n202400633,Library,hold,150.00,Overdue\n"
            tampered = b"student_id,requirement,status,amount_due,remarks\n202400633,Library,cleared,0.00,Hacked\n"
            csv_file.write_bytes(tampered)
            csv_file.with_suffix(".csv.sig").write_text(compute_hmac_sha256(original), encoding="utf-8")

            res = ingest_drop_folder(base)
            self.assertEqual(res["files_failed"], 1)
            self.assertIn("HMAC signature mismatch", res["details"][0]["error"])

    def test_12_replayed_file_rejected_to_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            inc = base / "incoming"
            inc.mkdir()
            payload = b"student_id,requirement,status,amount_due,remarks\n202400633,Library,hold,150.00,Overdue\n"
            (inc / "batch1.csv").write_bytes(payload)
            res1 = ingest_drop_folder(base)
            self.assertEqual(res1["files_processed"], 1)

            (inc / "batch1_replay.csv").write_bytes(payload)
            res2 = ingest_drop_folder(base)
            self.assertEqual(res2["files_failed"], 1)
            self.assertIn("Replay detected", res2["details"][0]["error"])

    def test_13_disallowed_requirement_in_csv_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            inc = base / "incoming"
            inc.mkdir()
            (inc / "bad_req.csv").write_bytes(b"student_id,requirement,status,amount_due,remarks\n202400633,DROP_TABLE,hold,10,x\n")
            res = ingest_drop_folder(base)
            self.assertEqual(res["files_failed"], 1)

    def test_14_generate_and_verify_signed_slip_succeeds(self):
        self._auth_as(self.admin_user)
        gen_resp = self.client.get("/api/v1/integrations/signed-slip/202400633/")
        self.assertEqual(gen_resp.status_code, 200)
        data = gen_resp.json()["data"]
        verify_resp = self.client.get(f"/api/v1/integrations/verify-slip/?code={data['short_code']}&sig={data['hmac_signature']}")
        self.assertEqual(verify_resp.status_code, 200)
        self.assertTrue(verify_resp.json()["data"]["valid"])

    def test_15_tampered_slip_signature_rejected_403(self):
        self._auth_as(self.admin_user)
        gen_resp = self.client.get("/api/v1/integrations/signed-slip/202400633/")
        code = gen_resp.json()["data"]["short_code"]
        verify_resp = self.client.get(f"/api/v1/integrations/verify-slip/?code={code}&sig=000000000000000000000000")
        self.assertEqual(verify_resp.status_code, 403)

    def test_16_student_id_masking_format(self):
        self.assertEqual(mask_student_id("202400633"), "2024****33")

    def test_17_daily_hold_summary_per_office(self):
        self.item.status = StudentClearanceItem.ItemStatus.HAS_ISSUE
        self.item.amount_due = "150.00"
        self.item.save()
        self._auth_as(self.admin_user)
        resp = self.client.get("/api/v1/integrations/daily-hold-summary/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["data"]["total_students_on_hold"], 1)

    @patch("api.integrations.services.requests.get")
    def test_18_holiday_deadline_skips_weekends_and_holidays(self, mock_get):
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = [{"date": "2026-12-25", "localName": "Christmas Day"}]
        resp = self.client.get("/api/v1/integrations/deadline-check/?start_date=2026-12-24&business_days=2")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["data"]["computed_deadline"], "2026-12-29")

    def test_19_registrar_sync_is_idempotent(self):
        self._auth_as(self.admin_user)
        r1 = self.client.post("/api/v1/integrations/registrar-sync/", {"student_id": "202400633"}, format="json")
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.json()["data"]["clearances_updated"], 1)

        r2 = self.client.post("/api/v1/integrations/registrar-sync/", {"student_id": "202400633"}, format="json")
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["data"]["clearances_updated"], 0)

    def test_20_unknown_student_registrar_sync_returns_404(self):
        self._auth_as(self.admin_user)
        resp = self.client.post("/api/v1/integrations/registrar-sync/", {"student_id": "209999999"}, format="json")
        self.assertEqual(resp.status_code, 404)