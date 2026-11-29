"""API views for Local Batch Upload feature."""
import json
import os

from rest_framework import status
from rest_framework.decorators import api_view
from rest_framework.response import Response

from apps.core.models.local_batch import LocalBatchJob, LocalBatchVideo
from apps.core.models.topic import Topic


_VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v"}


def _scan_folder(folder_path: str) -> list[dict]:
    """Scan a folder and return a list of video file info dicts."""
    if not os.path.isdir(folder_path):
        return []

    files = []
    for entry in sorted(os.scandir(folder_path), key=lambda e: e.name):
        if entry.is_file():
            ext = os.path.splitext(entry.name)[1].lower()
            if ext in _VIDEO_EXTENSIONS:
                files.append({
                    "filename": entry.name,
                    "path": entry.path,
                    "size_bytes": entry.stat().st_size,
                })
    return files


@api_view(["GET"])
def scan_folder(request):
    """
    Scan a local folder and return the list of video files found.

    GET /api/local-batch/scan-folder/?path=<folder_path>
    """
    folder_path = request.GET.get("path", "").strip()
    if not folder_path:
        return Response({"error": "Thiếu tham số 'path'"}, status=status.HTTP_400_BAD_REQUEST)

    if not os.path.isdir(folder_path):
        return Response(
            {"error": f"Thư mục không tồn tại: {folder_path}"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    files = _scan_folder(folder_path)
    total_bytes = sum(f["size_bytes"] for f in files)
    return Response({
        "folder": folder_path,
        "video_count": len(files),
        "total_bytes": total_bytes,
        "files": files,
    })


@api_view(["GET"])
def capacity_preview(request):
    """
    Return topic capacity preview (profiles + remaining slots).

    GET /api/local-batch/capacity/?topic_id=<uuid>
    """
    topic_id = request.GET.get("topic_id", "").strip()
    if not topic_id:
        return Response({"error": "Thiếu tham số 'topic_id'"}, status=status.HTTP_400_BAD_REQUEST)

    from apps.core.services.local_batch_distributor import get_capacity_preview
    preview = get_capacity_preview(topic_id)
    return Response(preview)


@api_view(["POST"])
def create_and_start_batch(request):
    """
    Create a LocalBatchJob from a local folder + topic, then start processing.

    POST /api/local-batch/create/
    Body (JSON):
    {
        "label": "Batch ngày 27/7",
        "topic_id": "<uuid>",
        "folder_path": "C:\\Users\\...\\videos"
    }
    """
    data = request.data
    label = data.get("label", "").strip()
    topic_id = data.get("topic_id", "").strip()
    folder_path = data.get("folder_path", "").strip()

    if not label:
        return Response({"error": "Thiếu 'label'"}, status=status.HTTP_400_BAD_REQUEST)
    if not topic_id:
        return Response({"error": "Thiếu 'topic_id'"}, status=status.HTTP_400_BAD_REQUEST)
    if not folder_path:
        return Response({"error": "Thiếu 'folder_path'"}, status=status.HTTP_400_BAD_REQUEST)

    # Validate topic
    try:
        topic = Topic.objects.get(id=topic_id)
    except Topic.DoesNotExist:
        return Response({"error": "Topic không tồn tại"}, status=status.HTTP_400_BAD_REQUEST)

    # Scan folder
    files = _scan_folder(folder_path)
    if not files:
        return Response(
            {"error": f"Không tìm thấy file video nào trong thư mục: {folder_path}"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Create job
    job = LocalBatchJob.objects.create(
        label=label,
        topic=topic,
        folder_path=folder_path,
        total_videos=len(files),
        status=LocalBatchJob.Status.DRAFT,
    )

    # Create video records
    LocalBatchVideo.objects.bulk_create([
        LocalBatchVideo(
            batch=job,
            original_filename=f["filename"],
            file_path=f["path"],
            file_size_bytes=f["size_bytes"],
            status=LocalBatchVideo.Status.PENDING,
        )
        for f in files
    ])

    # Pre-assign videos immediately upon creation so UI reflects assigned profiles right away
    from apps.core.services.local_batch_distributor import pre_assign_videos
    pre_assign_videos(job)
    job.status = LocalBatchJob.Status.PROCESSING
    job.started_at = timezone.now()
    job.save(update_fields=["status", "started_at"])

    # Directly queue one Celery task per assigned video
    # (no middleman start_local_batch to avoid broker connectivity chain failures)
    from apps.core.tasks.local_batch import upload_and_distribute_local_video
    videos = job.videos.filter(status=LocalBatchVideo.Status.PENDING)
    for video in videos:
        upload_and_distribute_local_video.apply_async(
            args=[str(video.id)],
            queue="celery",
        )

    return Response(
        {
            "status": "accepted",
            "job_id": str(job.id),
            "label": job.label,
            "total_videos": job.total_videos,
            "message": f"Đã tạo batch và bắt đầu xử lý {len(files)} video.",
        },
        status=status.HTTP_202_ACCEPTED,
    )


@api_view(["GET"])
def batch_status(request, job_id):
    """
    Get current status of a batch job + per-video breakdown.

    GET /api/local-batch/<job_id>/status/
    """
    try:
        job = LocalBatchJob.objects.get(id=job_id)
    except LocalBatchJob.DoesNotExist:
        return Response({"error": "Batch không tồn tại"}, status=status.HTTP_404_NOT_FOUND)

    videos = job.videos.select_related("assigned_profile", "uploaded_to_profile").order_by("created_at")

    video_list = [
        {
            "id": str(v.id),
            "filename": v.original_filename,
            "size_bytes": v.file_size_bytes,
            "status": v.status,
            "assigned_profile": v.assigned_profile.profile_name if v.assigned_profile else None,
            "uploaded_to_profile": v.uploaded_to_profile.profile_name if v.uploaded_to_profile else None,
            "error": v.error_log,
            "uploaded_at": v.uploaded_at.isoformat() if v.uploaded_at else None,
        }
        for v in videos
    ]

    return Response({
        "job_id": str(job.id),
        "label": job.label,
        "topic": job.topic.name,
        "status": job.status,
        "progress_pct": job.progress_pct,
        "total_videos": job.total_videos,
        "uploaded_count": job.uploaded_count,
        "failed_count": job.failed_count,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
        "videos": video_list,
    })


@api_view(["GET"])
def batch_list(request):
    """
    List all LocalBatchJobs, most recent first.

    GET /api/local-batch/
    """
    jobs = LocalBatchJob.objects.select_related("topic").order_by("-created_at")[:50]
    data = [
        {
            "job_id": str(j.id),
            "label": j.label,
            "topic": j.topic.name,
            "status": j.status,
            "progress_pct": j.progress_pct,
            "total_videos": j.total_videos,
            "uploaded_count": j.uploaded_count,
            "failed_count": j.failed_count,
            "created_at": j.created_at.isoformat(),
        }
        for j in jobs
    ]
    return Response({"jobs": data})
