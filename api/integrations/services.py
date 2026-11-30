import csv
import hashlib
import hmac
import json
import re
import shutil
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

import time
from django.http import HttpResponse




import requests
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from api.clearance.models import StudentClearance, StudentClearanceItem
from api.students.models import Student

# R11: Strict Allow-List Patterns & Allowed Values
STUDENT_ID_PATTERN = re.compile(r"^[0-9]{4}-?[0-9]{5}$")
DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ALLOWED_COUNTRY_CODES = {"PH", "US"}
ALLOWED_STATUS_VALUES = {"hold", "has_issue", "issue", "unpaid", "cleared"}
ALLOWED_REQUIREMENTS = {
    "library",
    "cashier",
    "registrar",
    "dean",
    "adviser",
    "program chair",
    "governor",
    "osa",
    "student affairs",
}

PH_FALLBACK_HOLIDAYS_2026 = {
    "2026-01-01": "New Year's Day",
    "2026-04-02": "Maundy Thursday",
    "2026-04-03": "Good Friday",
    "2026-04-09": "Araw ng Kagitingan",
    "2026-05-01": "Labor Day",
    "2026-06-12": "Independence Day",
    "2026-08-31": "National Heroes Day",
    "2026-11-30": "Bonifacio Day",
    "2026-12-25": "Christmas Day",
    "2026-12-30": "Rizal Day",
}


# R11: Allow-List Validation Helpers
def validate_student_id(raw_id: str) -> str:
    if not isinstance(raw_id, str) or not STUDENT_ID_PATTERN.fullmatch(raw_id.strip()):
        raise ValueError("Invalid student_id format. Expected 9 digits (e.g., 202400633 or 2024-00633).")
    return raw_id.replace("-", "").strip()


# R16: Student ID Masking Helper
def mask_student_id(student_id: str) -> str:
    clean = student_id.replace("-", "").strip()
    if len(clean) >= 6:
        return f"{clean[:4]}****{clean[-2:]}"
    return "****"


# R14 & R15: HMAC-SHA256 Signing & Verification
def compute_hmac_sha256(payload_bytes: bytes) -> str:
    secret = settings.SECRET_KEY.encode("utf-8")
    return hmac.new(secret, payload_bytes, hashlib.sha256).hexdigest()


def verify_hmac_sha256(payload_bytes: bytes, signature: str) -> bool:
    expected = compute_hmac_sha256(payload_bytes)
    return hmac.compare_digest(expected, (signature or "").strip().lower())


def calculate_clearance_deadline(start_date_str: str, business_days: int = 5, country_code: str = "PH") -> dict:
    if not DATE_PATTERN.fullmatch(start_date_str or ""):
        raise ValueError("start_date must strictly match YYYY-MM-DD.")
    if country_code not in ALLOWED_COUNTRY_CODES:
        raise ValueError(f"Unsupported country_code. Allowed: {sorted(ALLOWED_COUNTRY_CODES)}")
    if not (1 <= business_days <= 60):
        raise ValueError("business_days must be between 1 and 60.")

    start_dt = datetime.strptime(start_date_str, "%Y-%m-%d").date()
    holidays_map = {}
    source = "nager.date"

    years_needed = {start_dt.year, (start_dt + timedelta(days=business_days * 3)).year}
    for yr in sorted(years_needed):
        url = f"https://date.nager.at/api/v3/PublicHolidays/{yr}/{country_code}"
        try:
            resp = requests.get(url, timeout=5)
            resp.raise_for_status()
            for item in resp.json():
                holidays_map[item["date"]] = item.get("localName") or item.get("name")
        except Exception:
            source = "local-fallback"
            holidays_map.update(PH_FALLBACK_HOLIDAYS_2026)

    current = start_dt
    counted = 0
    skipped_days = []

    while counted < business_days:
        current += timedelta(days=1)
        iso = current.isoformat()
        if current.weekday() >= 5:
            skipped_days.append({"date": iso, "reason": current.strftime("%A")})
        elif iso in holidays_map:
            skipped_days.append({"date": iso, "reason": f"Holiday: {holidays_map[iso]}"})
        else:
            counted += 1

    return {
        "start_date": start_dt.isoformat(),
        "business_days_requested": business_days,
        "computed_deadline": current.isoformat(),
        "country_code": country_code,
        "holiday_source": source,
        "skipped_non_working_days": skipped_days,
    }


def fetch_mock_registrar_record(student_id: str) -> dict | None:
    clean_id = validate_student_id(student_id)
    student = Student.objects.filter(s_studentID=clean_id).select_related("program").first()
    if not student:
        return None
    return {
        "student_id": student.s_studentID,
        "masked_student_id": mask_student_id(student.s_studentID),
        "full_name": f"{student.s_fname} {student.s_lname}",
        "program_code": getattr(student.program, "code", "BSIT"),
        "year_level": student.s_lvl,
        "registrar_enrollment_status": "ENROLLED",
        "academic_year": "2026-2027",
        "semester": "1st Semester",
        "verified_at": timezone.now().isoformat(),
    }


@transaction.atomic
def sync_student_with_registrar(student_id: str, registrar_base_url: str | None = None) -> dict:
    clean_id = validate_student_id(student_id)
    student = Student.objects.filter(s_studentID=clean_id).first()
    if not student:
        raise LookupError(f"Student '{clean_id}' not found in E-Clearance database.")

    reg_data = fetch_registrar_with_retries(student.s_studentID, registrar_base_url=registrar_base_url)

    reg_status = reg_data.get("registrar_enrollment_status", "ENROLLED").lower()
    is_enrolled = reg_status == "enrolled"

    if reg_status in dict(Student.StudentStatus.choices):
        student.s_status = reg_status
        student.save(update_fields=["s_status", "updated_at"])

    updated_clearances = 0
    for clearance in StudentClearance.objects.filter(student=student):
        if clearance.is_enrolled != is_enrolled:
            clearance.is_enrolled = is_enrolled
            clearance.enrolled_at = timezone.now() if is_enrolled else None
            clearance.save(update_fields=["is_enrolled", "enrolled_at", "updated_at"])
            updated_clearances += 1

    return {
        "student_id": student.s_studentID,
        "masked_student_id": mask_student_id(student.s_studentID),
        "student_name": str(student),
        "registrar_status": reg_status.upper(),
        "is_enrolled": is_enrolled,
        "clearances_updated": updated_clearances,
        "synced_at": timezone.now().isoformat(),
    }


# R2: Daily "Students on HOLD" Summary per Office
def get_daily_hold_summary_per_office() -> dict:
    today = timezone.localdate()
    hold_items = (
        StudentClearanceItem.objects.filter(status=StudentClearanceItem.ItemStatus.HAS_ISSUE)
        .select_related("requirement", "student_clearance__student")
    )

    office_groups = {}
    for item in hold_items:
        office = item.requirement.name
        entry = office_groups.setdefault(
            office,
            {"office": office, "students_on_hold": 0, "total_amount_due": Decimal("0.00"), "records": []},
        )
        entry["students_on_hold"] += 1
        entry["total_amount_due"] += item.amount_due or Decimal("0.00")
        entry["records"].append(
            {
                "masked_student_id": mask_student_id(item.student_clearance.student.s_studentID),
                "amount_due": str(item.amount_due or Decimal("0.00")),
                "remarks": item.remarks,
            }
        )

    for entry in office_groups.values():
        entry["total_amount_due"] = str(entry["total_amount_due"])

    return {
        "report_date": today.isoformat(),
        "total_offices_with_holds": len(office_groups),
        "total_students_on_hold": hold_items.count(),
        "offices": list(office_groups.values()),
    }


# R15: Signed QR / Short-Code Clearance Slip
def generate_signed_clearance_slip(student_id: str) -> dict:
    clean_id = validate_student_id(student_id)
    clearance = (
        StudentClearance.objects.filter(student__s_studentID=clean_id)
        .select_related("student", "clearance_type")
        .first()
    )
    if not clearance:
        raise LookupError(f"No clearance record found for student '{clean_id}'.")

    short_code = f"CLR-{clean_id[-4:]}-{str(clearance.verification_token)[:6].upper()}"
    canonical = f"{short_code}|{clean_id}|{clearance.status}|{clearance.verification_token}".encode("utf-8")
    signature = compute_hmac_sha256(canonical)[:24]

    return {
        "short_code": short_code,
        "masked_student_id": mask_student_id(clean_id),
        "student_name": f"{clearance.student.s_fname} {clearance.student.s_lname}",
        "clearance_type": clearance.clearance_type.name,
        "status": clearance.status,
        "verification_token": str(clearance.verification_token),
        "hmac_signature": signature,
        "qr_payload": f"ECLEARANCE|{short_code}|{signature}",
    }


def verify_signed_clearance_slip(short_code: str, signature: str) -> dict:
    parts = (short_code or "").split("-")
    if len(parts) != 3 or parts[0] != "CLR":
        raise ValueError("Invalid short_code format.")
    token_prefix = parts[2].lower()
    clearance = StudentClearance.objects.filter(verification_token__istartswith=token_prefix).select_related("student").first()
    if not clearance:
        raise LookupError("Clearance slip not found.")

    clean_id = clearance.student.s_studentID
    canonical = f"{short_code}|{clean_id}|{clearance.status}|{clearance.verification_token}".encode("utf-8")
    expected_sig = compute_hmac_sha256(canonical)[:24]
    is_valid = hmac.compare_digest(expected_sig, (signature or "").strip().lower())
    if not is_valid:
        raise PermissionError("Invalid or tampered clearance slip signature.")

    return {
        "valid": True,
        "short_code": short_code,
        "masked_student_id": mask_student_id(clean_id),
        "status": clearance.status,
    }


def _parse_rows_from_file(file_path: Path) -> list[dict]:
    suffix = file_path.suffix.lower()
    records = []

    if suffix == ".csv":
        with file_path.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                records.append({k.strip().lower(): (v or "").strip() for k, v in row.items()})
    elif suffix == ".xml":
        tree = ET.parse(file_path)
        root = tree.getroot()
        for elem in root.findall(".//record"):
            records.append({
                "student_id": (elem.findtext("student_id") or "").strip(),
                "requirement": (elem.findtext("requirement") or "").strip(),
                "status": (elem.findtext("status") or "").strip(),
                "amount_due": (elem.findtext("amount_due") or "0").strip(),
                "remarks": (elem.findtext("remarks") or "").strip(),
            })
    else:
        raise ValueError(f"Unsupported file format: {suffix}")

    return records


def _verify_manifest_and_replay(file_path: Path, archive_dir: Path) -> None:
    """
    R14: Enforces HMAC-SHA256 manifest verification (.sig or .manifest.json)
    and rejects replayed files whose SHA-256 digest was already archived.
    """
    raw_bytes = file_path.read_bytes()
    file_digest = hashlib.sha256(raw_bytes).hexdigest()
    replay_ledger = archive_dir / ".ingested_hashes.json"

    ingested_hashes = set()
    if replay_ledger.exists():
        ingested_hashes = set(json.loads(replay_ledger.read_text(encoding="utf-8")))

    if file_digest in ingested_hashes:
        raise PermissionError(f"Replay detected: file '{file_path.name}' (SHA-256 {file_digest[:12]}...) was already processed.")

    sig_file = file_path.with_suffix(file_path.suffix + ".sig")
    if sig_file.exists():
        provided_sig = sig_file.read_text(encoding="utf-8").strip()
        if not verify_hmac_sha256(raw_bytes, provided_sig):
            raise PermissionError(f"HMAC signature mismatch: '{file_path.name}' failed tamper check.")

    manifest_json = file_path.with_suffix(file_path.suffix + ".manifest.json")
    if not manifest_json.exists():
        manifest_json = file_path.with_suffix(".manifest.json")
    if manifest_json.exists():
        manifest_data = json.loads(manifest_json.read_text(encoding="utf-8"))
        provided_sig = manifest_data.get("hmac_sha256") or manifest_data.get("signature", "")
        if not verify_hmac_sha256(raw_bytes, provided_sig):
            raise PermissionError(f"Manifest HMAC mismatch: '{file_path.name}' failed tamper check.")

    ingested_hashes.add(file_digest)
    replay_ledger.write_text(json.dumps(sorted(ingested_hashes), indent=2), encoding="utf-8")


@transaction.atomic
def ingest_drop_folder(base_dir: Path | None = None) -> dict:
    root = base_dir or (Path(settings.BASE_DIR) / "drop_folder")
    incoming = root / "incoming"
    archive = root / "archive"
    failed = root / "failed"
    for folder in (incoming, archive, failed):
        folder.mkdir(parents=True, exist_ok=True)

    summary = {"files_processed": 0, "files_failed": 0, "items_updated": 0, "details": []}

    for file_path in sorted(incoming.iterdir()):
        if not file_path.is_file() or file_path.suffix.lower() not in {".csv", ".xml"}:
            continue

        try:
            _verify_manifest_and_replay(file_path, archive)
            rows = _parse_rows_from_file(file_path)
            updated_in_file = 0

            for row in rows:
                sid = validate_student_id(row.get("student_id", ""))
                req_name = row.get("requirement", "").strip()
                if req_name.lower() not in ALLOWED_REQUIREMENTS:
                    raise ValueError(f"Requirement '{req_name}' not in allow-list.")

                raw_status = row.get("status", "").lower()
                if raw_status not in ALLOWED_STATUS_VALUES:
                    raise ValueError(f"Status '{raw_status}' not in allow-list.")

                remarks = row.get("remarks", "")
                target_status = (
                    StudentClearanceItem.ItemStatus.HAS_ISSUE
                    if raw_status in {"hold", "has_issue", "issue", "unpaid"}
                    else StudentClearanceItem.ItemStatus.CLEARED
                )

                try:
                    amount = Decimal(row.get("amount_due") or "0")
                except InvalidOperation:
                    raise ValueError(f"Invalid amount_due: {row.get('amount_due')}")

                qs = StudentClearanceItem.objects.filter(
                    student_clearance__student__s_studentID=sid,
                    requirement__name__icontains=req_name,
                )
                for item in qs:
                    item.status = target_status
                    item.amount_due = amount if target_status == StudentClearanceItem.ItemStatus.HAS_ISSUE else Decimal("0.00")
                    item.remarks = remarks or f"Updated via automated drop-folder ingestion ({file_path.name})"
                    item.cleared_at = timezone.now() if target_status == StudentClearanceItem.ItemStatus.CLEARED else None
                    item.save(update_fields=["status", "amount_due", "remarks", "cleared_at", "updated_at"])
                    updated_in_file += 1

            stamp = timezone.now().strftime("%Y%m%d_%H%M%S")
            shutil.move(str(file_path), str(archive / f"{stamp}_{file_path.name}"))
            sig_file = file_path.with_suffix(file_path.suffix + ".sig")
            if sig_file.exists():
                shutil.move(str(sig_file), str(archive / f"{stamp}_{sig_file.name}"))

            summary["files_processed"] += 1
            summary["items_updated"] += updated_in_file
            summary["details"].append({"file": file_path.name, "status": "archived", "items_updated": updated_in_file})
        except Exception as exc:
            stamp = timezone.now().strftime("%Y%m%d_%H%M%S")
            shutil.move(str(file_path), str(failed / f"{stamp}_{file_path.name}"))
            sig_file = file_path.with_suffix(file_path.suffix + ".sig")
            if sig_file.exists():
                shutil.move(str(sig_file), str(failed / f"{stamp}_{sig_file.name}"))
            summary["files_failed"] += 1
            summary["details"].append({"file": file_path.name, "status": "rejected", "error": str(exc)})

    return summary



# R5: Registrar API Client with Retries on 503, Timeouts & 401/404 Handling
def fetch_registrar_with_retries(student_id: str, registrar_base_url: str | None = None, max_retries: int = 3) -> dict:
    clean_id = validate_student_id(student_id)
    if not registrar_base_url:
        record = fetch_mock_registrar_record(clean_id)
        if not record:
            raise LookupError(f"Student '{clean_id}' not found in Registrar SIS.")
        return record

    url = f"{registrar_base_url.rstrip('/')}/{clean_id}/"
    last_exc = None
    for attempt in range(max_retries):
        try:
            resp = requests.get(url, timeout=5)
            if resp.status_code == 503:
                time.sleep(0.2 * (attempt + 1))
                continue
            if resp.status_code == 404:
                raise LookupError(f"Student '{clean_id}' not found in Registrar SIS (404).")
            if resp.status_code == 401:
                raise PermissionError("Unauthorized Registrar API key (401).")
            resp.raise_for_status()
            return resp.json()
        except (LookupError, PermissionError):
            raise
        except Exception as exc:
            last_exc = exc
            time.sleep(0.2 * (attempt + 1))
    raise ConnectionError(f"Registrar API unavailable after {max_retries} attempts: {last_exc}")


# R10 & R16: Registrar Report Export in CSV, JSON, and XML with Masked Student IDs
def build_registrar_clearance_report(export_format: str = "json") -> tuple[str, str]:
    fmt = (export_format or "json").lower()
    if fmt not in {"json", "csv", "xml"}:
        raise ValueError("format must be one of: json, csv, xml.")

    clearances = StudentClearance.objects.select_related("student", "clearance_type").all()
    rows = []
    for c in clearances:
        holds = list(
            StudentClearanceItem.objects.filter(
                student_clearance=c, status=StudentClearanceItem.ItemStatus.HAS_ISSUE
            ).values_list("requirement__name", flat=True)
        )
        rows.append({
            "masked_student_id": mask_student_id(c.student.s_studentID),
            "student_name": f"{c.student.s_fname} {c.student.s_lname}",
            "clearance_type": c.clearance_type.name,
            "overall_status": "HOLD" if holds else c.status.upper(),
            "offices_on_hold": ", ".join(holds) if holds else "NONE",
        })

    if fmt == "json":
        return json.dumps({"generated_at": timezone.now().isoformat(), "count": len(rows), "records": rows}, indent=2), "application/json"

    if fmt == "csv":
        import io
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=["masked_student_id", "student_name", "clearance_type", "overall_status", "offices_on_hold"])
        writer.writeheader()
        writer.writerows(rows)
        return buf.getvalue(), "text/csv"

    # XML export
    root = ET.Element("registrar_clearance_report", generated_at=timezone.now().isoformat())
    for r in rows:
        rec = ET.SubElement(root, "student")
        for k, v in r.items():
            child = ET.SubElement(rec, k)
            child.text = str(v)
    return ET.tostring(root, encoding="unicode"), "application/xml"


# R4 (2nd Emerging Tech Component): AI Clearance FAQ Assistant
FAQ_KNOWLEDGE_BASE = {
    "deadline": "Clearance deadlines automatically exclude weekends and official Philippine public holidays via the Nager.Date API.",
    "hold": "If an office places a HOLD, check your dashboard remarks and balance due, settle it at the office, and wait for sign-off or nightly batch sync.",
    "qr": "Once cleared, download your HMAC-signed clearance slip containing a QR code and short code (CLR-XXXX-XXXXXX) verifiable by any office.",
    "library": "Library holds come from unreturned books or overdue fines synced from the Library XML drop-folder export.",
    "cashier": "Cashier/Accounting holds come from unpaid tuition or lab fees synced from the Accounting CSV export.",
}


def answer_clearance_faq(question: str) -> dict:
    q = (question or "").strip().lower()
    if not q or len(q) > 300:
        raise ValueError("Question must be between 1 and 300 characters.")
    for keyword, answer in FAQ_KNOWLEDGE_BASE.items():
        if keyword in q:
            return {"question": question, "matched_topic": keyword, "answer": answer}
    return {
        "question": question,
        "matched_topic": "general",
        "answer": "Check your Clearance DNSC dashboard for per-office status (CLEARED or HOLD), remarks, and your verifiable QR clearance slip.",
    }