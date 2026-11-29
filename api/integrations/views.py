from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework import status

from .services import (
    calculate_clearance_deadline,
    fetch_mock_registrar_record,
    ingest_drop_folder,
    sync_student_with_registrar,
)


class HolidayDeadlineView(APIView):
    """GET /api/v1/integrations/deadline-check/?start_date=2026-12-23&business_days=5"""
    permission_classes = [AllowAny]

    def get(self, request):
        start_date = request.query_params.get("start_date", "2026-12-23")
        try:
            business_days = int(request.query_params.get("business_days", 5))
            result = calculate_clearance_deadline(start_date, business_days)
            return Response(result, status=status.HTTP_200_OK)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


class MockRegistrarStudentView(APIView):
    """GET /api/v1/integrations/mock-registrar/<student_id>/"""
    permission_classes = [AllowAny]

    def get(self, request, student_id):
        record = fetch_mock_registrar_record(student_id)
        if not record:
            return Response({"detail": "Student not found in Registrar SIS."}, status=status.HTTP_404_NOT_FOUND)
        return Response(record, status=status.HTTP_200_OK)


class RegistrarSyncView(APIView):
    """POST /api/v1/integrations/registrar-sync/  Body: {"student_id": "202400633"}"""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        student_id = request.data.get("student_id")
        if not student_id:
            return Response({"detail": "student_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            local_registrar_url = request.build_absolute_uri("/api/v1/integrations/mock-registrar/")
            result = sync_student_with_registrar(student_id, registrar_base_url=local_registrar_url)
            return Response(result, status=status.HTTP_200_OK)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_404_NOT_FOUND)
        except Exception as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)


class DropFolderIngestView(APIView):
    """POST /api/v1/integrations/ingest-holds/"""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        result = ingest_drop_folder()
        return Response(result, status=status.HTTP_200_OK)