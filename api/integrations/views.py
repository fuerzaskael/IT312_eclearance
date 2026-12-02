from django.http import HttpResponse
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .services import (
    answer_clearance_faq,
    build_registrar_clearance_report,
    calculate_clearance_deadline,
    fetch_mock_registrar_record,
    generate_signed_clearance_slip,
    get_daily_hold_summary_per_office,
    ingest_drop_folder,
    sync_student_with_registrar,
    verify_signed_clearance_slip,
)


class HolidayDeadlineView(APIView):
    permission_classes = [AllowAny]

    @extend_schema(
        tags=["Integrations"],
        summary="Calculate business-day clearance deadline via Nager.Date",
        parameters=[
            OpenApiParameter(
                name="start_date",
                type=str,
                location=OpenApiParameter.QUERY,
                description="YYYY-MM-DD (e.g. 2026-12-23)",
                required=False,
            ),
            OpenApiParameter(
                name="business_days",
                type=int,
                location=OpenApiParameter.QUERY,
                description="Working days to add (1-60)",
                default=5,
            ),
            OpenApiParameter(
                name="country_code",
                type=str,
                location=OpenApiParameter.QUERY,
                description="ISO country code (PH or US)",
                default="PH",
            ),
        ],
    )
    def get(self, request):
        start_date = request.query_params.get("start_date", timezone.localdate().isoformat())
        country_code = request.query_params.get("country_code", "PH").upper()
        try:
            business_days = int(request.query_params.get("business_days", 5))
            result = calculate_clearance_deadline(start_date, business_days, country_code)
            return Response(result, status=status.HTTP_200_OK)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


class MockRegistrarStudentView(APIView):
    permission_classes = [AllowAny]

    @extend_schema(tags=["Integrations"], summary="Simulated Registrar SIS student record")
    def get(self, request, student_id: str):
        try:
            record = fetch_mock_registrar_record(student_id)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        if not record:
            return Response({"detail": "Student not found in Registrar SIS."}, status=status.HTTP_404_NOT_FOUND)
        return Response(record, status=status.HTTP_200_OK)


class RegistrarSyncView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        tags=["Integrations"],
        summary="Sync student enrollment status with Registrar API",
        request=inline_serializer(
            name="RegistrarSyncRequest",
            fields={"student_id": serializers.CharField(default="202400633")},
        ),
    )
    def post(self, request):
        student_id = request.data.get("student_id")
        if not student_id:
            return Response({"detail": "student_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            host = request.get_host()
            local_registrar_url = (
                None
                if "testserver" in host
                else request.build_absolute_uri("/api/v1/integrations/mock-registrar/")
            )
            result = sync_student_with_registrar(student_id, registrar_base_url=local_registrar_url)
            return Response(result, status=status.HTTP_200_OK)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except LookupError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_404_NOT_FOUND)
        except Exception as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)


class DropFolderIngestView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(tags=["Integrations"], summary="Trigger HMAC-verified CSV/XML drop-folder clearance ingestion")
    def post(self, request):
        summary = ingest_drop_folder()
        return Response(summary, status=status.HTTP_200_OK)


class DailyHoldSummaryView(APIView):
    """R2: Daily 'students on HOLD' summary per office."""
    permission_classes = [IsAuthenticated]

    @extend_schema(tags=["Integrations"], summary="Daily students on HOLD summary per office (R2)")
    def get(self, request):
        return Response(get_daily_hold_summary_per_office(), status=status.HTTP_200_OK)


class SignedClearanceSlipView(APIView):
    """R15: Generate HMAC-signed QR & short-code clearance slip."""
    permission_classes = [IsAuthenticated]

    @extend_schema(tags=["Integrations"], summary="Generate signed QR & short-code clearance slip (R15)")
    def get(self, request, student_id: str):
        try:
            return Response(generate_signed_clearance_slip(student_id), status=status.HTTP_200_OK)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except LookupError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_404_NOT_FOUND)


class VerifySignedSlipView(APIView):
    """R15: Public endpoint for any office to verify a signed clearance slip."""
    permission_classes = [AllowAny]

    @extend_schema(
        tags=["Integrations"],
        summary="Verify signed short-code clearance slip (R15)",
        parameters=[
            OpenApiParameter(
                name="code",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Short code (e.g. CLR-0633-55B1BA)",
                required=True,
            ),
            OpenApiParameter(
                name="sig",
                type=str,
                location=OpenApiParameter.QUERY,
                description="24-char HMAC signature",
                required=True,
            ),
        ],
    )
    def get(self, request):
        code = request.query_params.get("code", "")
        sig = request.query_params.get("sig", "")
        try:
            return Response(verify_signed_clearance_slip(code, sig), status=status.HTTP_200_OK)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except LookupError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_404_NOT_FOUND)
        except PermissionError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)


class RegistrarReportExportView(APIView):
    """R10 & R16: Export Registrar report in CSV, JSON, or XML with masked student IDs."""
    permission_classes = [IsAuthenticated]

    @extend_schema(
        tags=["Integrations"],
        summary="Export Registrar clearance report in CSV, JSON, or XML (R10)",
        parameters=[
            OpenApiParameter(
                name="export_format",
                type=str,
                location=OpenApiParameter.QUERY,
                description="json, csv, or xml",
                default="json",
            ),
        ],
    )
    def get(self, request):
        fmt = request.query_params.get("export_format", "json").lower()
        try:
            content, content_type = build_registrar_clearance_report(fmt)
            resp = HttpResponse(content, content_type=content_type)
            resp["Content-Disposition"] = f'attachment; filename="registrar_report.{fmt}"'
            return resp
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


class ClearanceFaqAssistantView(APIView):
    """R4: AI FAQ Helper endpoint for student clearance inquiries."""
    permission_classes = [AllowAny]

    @extend_schema(
        tags=["Integrations"],
        summary="AI FAQ Assistant for student clearance questions (R4)",
        request=inline_serializer(
            name="FaqAssistantRequest",
            fields={"question": serializers.CharField(default="How does the clearance deadline and hold work?")},
        ),
    )
    def post(self, request):
        try:
            return Response(answer_clearance_faq(request.data.get("question", "")), status=status.HTTP_200_OK)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)