"""API URL configuration."""
from django.urls import path

from apps.api.views import health_check, webhook_video
from apps.api.local_batch_views import (
    scan_folder,
    capacity_preview,
    create_and_start_batch,
    batch_status,
    batch_list,
)
from apps.api.shorts_batch_views import (
    CreateShortsBatchJobView,
    ListShortsBatchJobsView,
    ShortsBatchJobDetailView,
    TriggerShortsBatchJobView,
)

urlpatterns = [
    path("health/", health_check, name="health-check"),
    path("upload_new_video", webhook_video, name="upload-new-video"),
    # Local Batch Upload
    path("local-batch/scan-folder/", scan_folder, name="local-batch-scan-folder"),
    path("local-batch/capacity/", capacity_preview, name="local-batch-capacity"),
    path("local-batch/create/", create_and_start_batch, name="local-batch-create"),
    path("local-batch/<str:job_id>/status/", batch_status, name="local-batch-status"),
    path("local-batch/", batch_list, name="local-batch-list"),
    # YouTube Shorts Batch Campaign
    path("shorts-batch/create/", CreateShortsBatchJobView.as_view(), name="shorts-batch-create"),
    path("shorts-batch/jobs/", ListShortsBatchJobsView.as_view(), name="shorts-batch-jobs"),
    path("shorts-batch/jobs/<str:job_id>/", ShortsBatchJobDetailView.as_view(), name="shorts-batch-job-detail"),
    path("shorts-batch/jobs/<str:job_id>/trigger/", TriggerShortsBatchJobView.as_view(), name="shorts-batch-job-trigger"),
]

