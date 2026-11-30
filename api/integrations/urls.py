from django.urls import path
from .views import (
    ClearanceFaqAssistantView,
    DailyHoldSummaryView,
    DropFolderIngestView,
    HolidayDeadlineView,
    MockRegistrarStudentView,
    RegistrarReportExportView,
    RegistrarSyncView,
    SignedClearanceSlipView,
    VerifySignedSlipView,
)

urlpatterns = [
    path("deadline-check/", HolidayDeadlineView.as_view(), name="integration-deadline-check"),
    path("mock-registrar/<str:student_id>/", MockRegistrarStudentView.as_view(), name="mock-registrar-student"),
    path("registrar-sync/", RegistrarSyncView.as_view(), name="integration-registrar-sync"),
    path("ingest-holds/", DropFolderIngestView.as_view(), name="integration-ingest-holds"),
    path("daily-hold-summary/", DailyHoldSummaryView.as_view(), name="integration-daily-hold-summary"),
    path("signed-slip/<str:student_id>/", SignedClearanceSlipView.as_view(), name="integration-signed-slip"),
    path("verify-slip/", VerifySignedSlipView.as_view(), name="integration-verify-slip"),
    path("registrar-report/", RegistrarReportExportView.as_view(), name="integration-registrar-report"),
    path("faq-assistant/", ClearanceFaqAssistantView.as_view(), name="integration-faq-assistant"),
]