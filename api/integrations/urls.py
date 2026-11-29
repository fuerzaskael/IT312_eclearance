from django.urls import path
from .views import (
    DropFolderIngestView,
    HolidayDeadlineView,
    MockRegistrarStudentView,
    RegistrarSyncView,
)

urlpatterns = [
    path("deadline-check/", HolidayDeadlineView.as_view(), name="integration-deadline-check"),
    path("mock-registrar/<str:student_id>/", MockRegistrarStudentView.as_view(), name="mock-registrar-student"),
    path("registrar-sync/", RegistrarSyncView.as_view(), name="integration-registrar-sync"),
    path("ingest-holds/", DropFolderIngestView.as_view(), name="integration-ingest-holds"),
]