import csv
import shutil
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

import requests
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from api.clearance.models import StudentClearance, StudentClearanceItem
from api.students.models import Student

# Fallback PH holidays if offline during local demo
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


def calculate_clearance_deadline(start_date_str: str, business_days: int = 5, country_code: str = "PH") -> dict:
    """
    Fetches public holidays from Nager.Date API and computes the clearance
    deadline skipping weekends and official holidays.
    """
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
    """Simulates an external Registrar SIS API response for a given student ID."""
    clean_id = student_id.replace("-", "").strip()
    student = Student.objects.filter(s_studentID__in=[student_id, clean_id]).select_related("program").first()
    if not student:
        return None
    return {
        "student_id": student.s_studentID,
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
    """
    Queries the Registrar API (external or local mock endpoint) and updates
    Student.s_status and active StudentClearance.is_enrolled idempotently.
    """
    clean_id = student_id.replace("-", "").strip()
    student = Student.objects.filter(s_studentID__in=[student_id, clean_id]).first()
    if not student:
        raise ValueError(f"Student '{student_id}' not found in E-Clearance database.")

    if registrar_base_url:
        resp = requests.get(f"{registrar_base_url.rstrip('/')}/{student.s_studentID}/", timeout=5)
        resp.raise_for_status()
        reg_data = resp.json()
    else:
        reg_data = fetch_mock_registrar_record(student.s_studentID)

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
        "student_name": str(student),
        "registrar_status": reg_status.upper(),
        "is_enrolled": is_enrolled,
        "clearances_updated": updated_clearances,
        "synced_at": timezone.now().isoformat(),
    }


def _parse_rows_from_file(file_path: Path) -> list[dict]:
    """Parses CSV or XML clearance hold files into normalized dicts."""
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


@transaction.atomic
def ingest_drop_folder(base_dir: Path | None = None) -> dict:
    """
    Scans drop_folder/incoming for CSV/XML files, updates matching
    StudentClearanceItem records, and archives processed files.
    """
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
            rows = _parse_rows_from_file(file_path)
            updated_in_file = 0

            for row in rows:
                sid = row.get("student_id", "").replace("-", "")
                req_name = row.get("requirement", "")
                raw_status = row.get("status", "").lower()
                remarks = row.get("remarks", "")

                target_status = (
                    StudentClearanceItem.ItemStatus.HAS_ISSUE
                    if raw_status in {"hold", "has_issue", "issue", "unpaid"}
                    else StudentClearanceItem.ItemStatus.CLEARED
                )

                try:
                    amount = Decimal(row.get("amount_due") or "0")
                except InvalidOperation:
                    amount = Decimal("0.00")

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
            summary["files_processed"] += 1
            summary["items_updated"] += updated_in_file
            summary["details"].append({"file": file_path.name, "status": "archived", "items_updated": updated_in_file})
        except Exception as exc:
            stamp = timezone.now().strftime("%Y%m%d_%H%M%S")
            shutil.move(str(file_path), str(failed / f"{stamp}_{file_path.name}"))
            summary["files_failed"] += 1
            summary["details"].append({"file": file_path.name, "status": "failed", "error": str(exc)})

    return summary