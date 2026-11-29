"""API views for YouTube Shorts batch download & distribution management."""
import json
import logging
from datetime import datetime

from django.http import JsonResponse
from django.views import View
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.utils.decorators import method_decorator

from apps.core.models.shorts_batch import ShortsBatchJob, ShortsBatchVideo
from apps.core.models.tiktok_profile import TikTokProfile
from apps.core.tasks.shorts_batch import (
    process_shorts_batch_download_and_render,
    trigger_shorts_batch_distribution,
)

logger = logging.getLogger(__name__)


@method_decorator(csrf_exempt, name="dispatch")
class CreateShortsBatchJobView(View):
    """POST /api/shorts-batch/create/ — Submit a new Shorts Batch Campaign."""

    def post(self, request, *args, **kwargs):
        try:
            data = json.loads(request.body.decode("utf-8"))
        except Exception:
            return JsonResponse({"error": "Invalid JSON body"}, status=400)

        channel_url = data.get("channel_url", "").strip()
        max_videos = int(data.get("max_videos", 10))
        upload_time_str = data.get("upload_time", "22:00").strip()
        profile_ids = data.get("profile_ids", [])
        label = data.get("label", "").strip()

        if not channel_url:
            return JsonResponse({"error": "Link kênh YouTube không được để trống"}, status=400)

        if not profile_ids:
            return JsonResponse({"error": "Vui lòng chọn ít nhất 1 TikTok Profile"}, status=400)

        try:
            t = datetime.strptime(upload_time_str, "%H:%M").time()
        except ValueError:
            return JsonResponse({"error": "Khung giờ upload không hợp lệ (định dạng HH:MM)"}, status=400)

        profiles = TikTokProfile.objects.filter(id__in=profile_ids)
        if not profiles.exists():
            return JsonResponse({"error": "Không tìm thấy profile đã chọn"}, status=400)

        if not label:
            # Generate auto label from URL
            clean_name = channel_url.split("/")[-1] or channel_url
            label = f"Shorts Campaign - {clean_name}"

        # Create Job
        job = ShortsBatchJob.objects.create(
            label=label,
            channel_url=channel_url,
            max_videos=max_videos,
            upload_time=t,
            status=ShortsBatchJob.Status.DRAFT,
        )
        job.profiles.set(profiles)

        # Trigger download & render pipeline background task
        process_shorts_batch_download_and_render.delay(str(job.id))

        return JsonResponse({
            "success": True,
            "job_id": str(job.id),
            "message": f"Đã khởi tạo campaign '{job.label}'. Đang tải & render video ngầm.",
        })


@method_decorator(csrf_exempt, name="dispatch")
class ListShortsBatchJobsView(View):
    """GET /api/shorts-batch/jobs/ — Return list of batch jobs."""

    def get(self, request, *args, **kwargs):
        jobs = ShortsBatchJob.objects.all().prefetch_related("profiles", "videos")
        result = []

        for job in jobs:
            profile_names = [p.profile_name for p in job.profiles.all()]
            result.append({
                "id": str(job.id),
                "label": job.label,
                "channel_url": job.channel_url,
                "max_videos": job.max_videos,
                "upload_time": job.upload_time.strftime("%H:%M"),
                "status": job.status,
                "status_display": job.get_status_display(),
                "total_videos": job.total_videos,
                "uploaded_count": job.uploaded_count,
                "failed_count": job.failed_count,
                "progress_pct": job.progress_pct,
                "profiles": profile_names,
                "created_at": job.created_at.strftime("%Y-%m-%d %H:%M:%S") if job.created_at else "",
            })

        return JsonResponse({"jobs": result})


@method_decorator(csrf_exempt, name="dispatch")
class ShortsBatchJobDetailView(View):
    """GET /api/shorts-batch/jobs/<job_id>/ — Detailed view of a job & its videos."""

    def get(self, request, job_id, *args, **kwargs):
        try:
            job = ShortsBatchJob.objects.prefetch_related("profiles", "videos").get(id=job_id)
        except ShortsBatchJob.DoesNotExist:
            return JsonResponse({"error": "Job not found"}, status=404)

        videos = []
        for v in job.videos.all():
            videos.append({
                "id": str(v.id),
                "title": v.title,
                "youtube_url": v.youtube_url,
                "r2_url": v.r2_url,
                "status": v.status,
                "status_display": v.get_status_display(),
                "assigned_profile": v.assigned_profile.profile_name if v.assigned_profile else None,
                "uploaded_to_profile": v.uploaded_to_profile.profile_name if v.uploaded_to_profile else None,
                "uploaded_at": v.uploaded_at.strftime("%Y-%m-%d %H:%M:%S") if v.uploaded_at else None,
                "error_log": v.error_log,
            })

        return JsonResponse({
            "job": {
                "id": str(job.id),
                "label": job.label,
                "channel_url": job.channel_url,
                "max_videos": job.max_videos,
                "upload_time": job.upload_time.strftime("%H:%M"),
                "status": job.status,
                "status_display": job.get_status_display(),
                "total_videos": job.total_videos,
                "uploaded_count": job.uploaded_count,
                "failed_count": job.failed_count,
                "progress_pct": job.progress_pct,
                "profiles": [p.profile_name for p in job.profiles.all()],
                "videos": videos,
            }
        })


@method_decorator(csrf_exempt, name="dispatch")
class TriggerShortsBatchJobView(View):
    """POST /api/shorts-batch/jobs/<job_id>/trigger/ — Manually force trigger task execution."""

    def post(self, request, job_id, *args, **kwargs):
        try:
            job = ShortsBatchJob.objects.get(id=job_id)
        except ShortsBatchJob.DoesNotExist:
            return JsonResponse({"error": "Job not found"}, status=404)

        if job.status in [ShortsBatchJob.Status.DRAFT, ShortsBatchJob.Status.FAILED]:
            process_shorts_batch_download_and_render.delay(str(job.id))
            return JsonResponse({"success": True, "message": f"Đã kích hoạt tải & render ngầm cho '{job.label}'."})
        else:
            trigger_shorts_batch_distribution(str(job.id))
            return JsonResponse({"success": True, "message": f"Đã kích hoạt phân phối thủ công cho '{job.label}'."})

