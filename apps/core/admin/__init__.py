"""Django Admin configuration for all core models."""
from django.contrib import admin

from apps.core.models import Topic, VPS, YouTubeChannel, TikTokProfile, Video, GeminiAPIKey, SystemConfig
from apps.core.models import LocalBatchJob, LocalBatchVideo
from apps.core.models import ShortsBatchJob, ShortsBatchVideo

from django.utils.html import format_html
from django.urls import reverse
from django.contrib.admin.actions import delete_selected

# Rename global delete_selected action to Vietnamese
def custom_delete_selected(modeladmin, request, queryset):
    return delete_selected(modeladmin, request, queryset)
custom_delete_selected.short_description = "❌ Xóa các bản ghi đã chọn (Hàng loạt)"

admin.site.disable_action("delete_selected")
admin.site.add_action(custom_delete_selected, "delete_selected")

class DeleteActionMixin:
    @admin.display(description="Action")
    def delete_button(self, obj):
        if not obj.pk:
            return ""
        url = reverse(f"admin:{obj._meta.app_label}_{obj._meta.model_name}_delete", args=[obj.pk])
        return format_html(
            '<a class="button" style="background-color: #ba2121; color: white; padding: 4px 8px; border-radius: 4px; text-decoration: none;" href="{}">Xóa</a>', 
            url
        )


# ── Topic ──────────────────────────────────────────────────────────────

@admin.register(Topic)
class TopicAdmin(DeleteActionMixin, admin.ModelAdmin):
    list_per_page = 20
    list_display = ["name", "slug", "channel_count", "profile_count", "created_at", "delete_button"]
    search_fields = ["name", "slug"]
    prepopulated_fields = {"slug": ("name",)}

    @admin.display(description="Channels")
    def channel_count(self, obj):
        return obj.youtube_channels.count()

    @admin.display(description="Profiles")
    def profile_count(self, obj):
        return obj.tiktok_profiles.count()


# ── YouTubeChannel ─────────────────────────────────────────────────────

@admin.register(YouTubeChannel)
class YouTubeChannelAdmin(DeleteActionMixin, admin.ModelAdmin):
    list_per_page = 20
    list_display = ["name", "channel_id", "topic", "is_active", "video_count", "created_at", "delete_button"]
    list_filter = ["is_active", "topic"]
    search_fields = ["name", "channel_id"]
    list_editable = ["topic", "is_active"]
    autocomplete_fields = ["topic"]
    actions = ["trigger_manual_scan"]
    change_list_template = "admin/core/youtubechannel/change_list.html"

    @admin.display(description="Videos")
    def video_count(self, obj):
        return obj.videos.count()

    @admin.action(description="📥 Quét và Phân phối Video chọn lọc")
    def trigger_manual_scan(self, request, queryset):
        from django.http import HttpResponseRedirect
        selected_ids = list(queryset.values_list("id", flat=True))
        request.session["selected_channel_ids"] = [str(x) for x in selected_ids]
        return HttpResponseRedirect("scan-config/")

    def get_urls(self):
        from django.urls import path
        urls = super().get_urls()
        custom_urls = [
            path("scan-config/", self.admin_site.admin_view(self.scan_config_view), name="youtubechannel_scan_config"),
            path("import-csv/", self.admin_site.admin_view(self.import_csv_view), name="youtubechannel_import_csv"),
            path(
                "export-no-topic-csv/",
                self.admin_site.admin_view(self.export_no_topic_csv_view),
                name="youtubechannel_export_no_topic_csv",
            ),
        ]
        return custom_urls + urls

    def export_no_topic_csv_view(self, request):
        from django.core.exceptions import PermissionDenied
        from django.http import HttpResponse
        from django.utils import timezone
        from apps.core.services.channel_export import export_channels_without_topic_csv

        if not self.has_view_permission(request):
            raise PermissionDenied
        filename = f"youtube-channels-chua-co-topic-{timezone.localtime():%Y%m%d-%H%M}.csv"
        response = HttpResponse(export_channels_without_topic_csv(), content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response

    def import_csv_view(self, request):
        from django.http import HttpResponseRedirect
        from django.shortcuts import render
        from django.contrib import messages
        from apps.core.services.channel_import import import_channels_from_csv

        max_bytes = 5 * 1024 * 1024  # 5 MB is far more than any realistic channel list

        if request.method == "POST":
            upload = request.FILES.get("csv_file")
            if not upload:
                self.message_user(request, "Vui lòng chọn file CSV.", level=messages.WARNING)
                return HttpResponseRedirect("./")
            if upload.size > max_bytes:
                self.message_user(request, "File quá lớn (tối đa 5 MB).", level=messages.ERROR)
                return HttpResponseRedirect("./")

            try:
                result = import_channels_from_csv(upload.read())
            except ValueError as exc:
                self.message_user(request, str(exc), level=messages.ERROR)
                return HttpResponseRedirect("./")

            self.message_user(
                request,
                f"Đã nhập {result.created} kênh. Bỏ qua {len(result.skipped)} kênh trùng/đã tồn tại.",
                level=messages.SUCCESS,
            )
            for err in result.errors[:20]:
                self.message_user(request, err, level=messages.WARNING)
            if len(result.errors) > 20:
                self.message_user(request, f"... và {len(result.errors) - 20} lỗi khác.", level=messages.WARNING)
            return HttpResponseRedirect("../")

        context = {
            **self.admin_site.each_context(request),
            "title": "Import kênh YouTube từ CSV",
            "opts": self.model._meta,
        }
        return render(request, "admin/core/youtubechannel/import_csv.html", context)

    def scan_config_view(self, request):
        from django.http import HttpResponseRedirect
        from django.shortcuts import render
        from django.contrib import messages
        from apps.core.tasks.fetch_videos import fetch_and_process_channel_videos_manual

        selected_ids = request.session.get("selected_channel_ids", [])
        if not selected_ids:
            self.message_user(request, "Vui lòng chọn ít nhất một kênh YouTube.", level=messages.WARNING)
            return HttpResponseRedirect("../")

        channels = YouTubeChannel.objects.filter(id__in=selected_ids)

        # Tính toán dung lượng trống cho từng kênh dựa trên Topic và các Profile tương ứng
        channels_with_capacity = []
        max_remaining_capacity = 0
        
        for channel in channels:
            remaining = 0
            if channel.topic:
                from apps.core.services.capacity import topic_remaining_capacity
                remaining = topic_remaining_capacity(channel.topic)
            
            channels_with_capacity.append({
                "instance": channel,
                "remaining_capacity": remaining,
                "topic_name": channel.topic.name if channel.topic else "Chưa gán chủ đề",
            })
            if remaining > max_remaining_capacity:
                max_remaining_capacity = remaining

        # Giá trị gợi ý mặc định là dung lượng trống lớn nhất tìm thấy (hoặc tối thiểu là 5 nếu tất cả bằng 0)
        default_max_videos = max_remaining_capacity if max_remaining_capacity > 0 else 5

        if request.method == "POST":
            max_videos = int(request.POST.get("max_videos", 5))
            min_views = int(request.POST.get("min_views", 0))
            topic_ids = request.POST.getlist("topic_ids")
            upload_to_r2 = request.POST.get("upload_to_r2") == "true"

            for channel in channels:
                fetch_and_process_channel_videos_manual.delay(
                    str(channel.id),
                    max_videos,
                    min_views,
                    topic_ids=topic_ids,
                    upload_to_r2=upload_to_r2,
                )

            self.message_user(
                request,
                f"Đã kích hoạt quét thành công cho {channels.count()} kênh. Tiến trình đang chạy ngầm.",
                level=messages.SUCCESS
            )
            if "selected_channel_ids" in request.session:
                del request.session["selected_channel_ids"]
            return HttpResponseRedirect("../")

        context = {
            **self.admin_site.each_context(request),
            "title": "Cấu hình quét và lọc video YouTube",
            "channels_with_capacity": channels_with_capacity,
            "default_max_videos": default_max_videos,
            "topics": Topic.objects.all().order_by("name"),
            "opts": self.model._meta,
        }
        return render(request, "admin/core/youtubechannel/scan_config.html", context)


# ── VPS ────────────────────────────────────────────────────────────────

@admin.register(VPS)
class VPSAdmin(DeleteActionMixin, admin.ModelAdmin):
    list_per_page = 20
    list_display = ["name", "host", "is_active", "max_concurrent_uploads", "running_now", "profile_count", "created_at", "delete_button"]
    list_filter = ["is_active"]
    search_fields = ["name", "host", "api_endpoint"]
    list_editable = ["is_active", "max_concurrent_uploads"]

    @admin.display(description="Profiles")
    def profile_count(self, obj):
        return obj.tiktok_profiles.count()

    @admin.display(description="Đang upload")
    def running_now(self, obj):
        from django.conf import settings
        from apps.core.services.vps_semaphore import get_active_count
        active = get_active_count(str(obj.id))
        limit = obj.max_concurrent_uploads or settings.VPS_MAX_CONCURRENT_UPLOADS
        if active >= limit:
            return f"🔴 {active}/{limit} FULL"
        return f"🟢 {active}/{limit}"


# ── TikTokProfile ──────────────────────────────────────────────────────

@admin.register(TikTokProfile)
class TikTokProfileAdmin(DeleteActionMixin, admin.ModelAdmin):
    list_per_page = 20
    list_display = [
        "profile_name", "topic", "vps", "is_active", "is_beta",
        "daily_video_limit", "capacity_status", "window_resets_at",
        "last_upload_display", "created_at", "delete_button"
    ]
    list_filter = ["is_active", "is_beta", "topic", "vps"]
    search_fields = ["profile_name"]
    list_editable = ["is_active", "is_beta", "daily_video_limit"]
    autocomplete_fields = ["topic", "vps"]
    actions = ["reset_daily_counters"]
    change_list_template = "admin/core/tiktokprofile/change_list.html"

    def get_urls(self):
        from django.urls import path
        urls = super().get_urls()
        custom_urls = [
            path("import-csv/", self.admin_site.admin_view(self.import_csv_view), name="tiktokprofile_import_csv"),
        ]
        return custom_urls + urls

    def import_csv_view(self, request):
        from django.http import HttpResponseRedirect
        from django.shortcuts import render
        from django.contrib import messages
        from apps.core.services.profile_import import import_profiles_from_csv

        max_bytes = 5 * 1024 * 1024

        if request.method == "POST":
            upload = request.FILES.get("csv_file")
            if not upload:
                self.message_user(request, "Vui lòng chọn file CSV.", level=messages.WARNING)
                return HttpResponseRedirect("./")
            if upload.size > max_bytes:
                self.message_user(request, "File quá lớn (tối đa 5 MB).", level=messages.ERROR)
                return HttpResponseRedirect("./")

            try:
                result = import_profiles_from_csv(upload.read())
            except ValueError as exc:
                self.message_user(request, str(exc), level=messages.ERROR)
                return HttpResponseRedirect("./")

            self.message_user(
                request,
                f"Đã nhập {result.created} profile. Bỏ qua {len(result.skipped)} profile đã tồn tại. "
                f"Tạo mới {len(result.topics_created)} group.",
                level=messages.SUCCESS,
            )
            if result.topics_created:
                self.message_user(
                    request,
                    "Group mới được tạo: " + ", ".join(result.topics_created),
                    level=messages.INFO,
                )
            for err in result.errors[:20]:
                self.message_user(request, err, level=messages.WARNING)
            if len(result.errors) > 20:
                self.message_user(request, f"... và {len(result.errors) - 20} lỗi khác.", level=messages.WARNING)
            return HttpResponseRedirect("../")

        context = {
            **self.admin_site.each_context(request),
            "title": "Import TikTok Profile từ CSV",
            "opts": self.model._meta,
        }
        return render(request, "admin/core/tiktokprofile/import_csv.html", context)

    @admin.display(description="Capacity (24h)")
    def capacity_status(self, obj):
        used = obj.used_in_window()
        limit = obj.daily_video_limit
        if used >= limit:
            return f"🔴 {used}/{limit} FULL"
        if used >= limit * 0.8:
            return f"🟡 {used}/{limit}"
        return f"🟢 {used}/{limit}"

    @admin.display(description="Reset lúc")
    def window_resets_at(self, obj):
        resets = obj.window_resets_at()
        if resets is None:
            return "— (chưa upload)"
        from django.utils import timezone
        return timezone.localtime(resets).strftime("%d/%m %H:%M")

    def get_queryset(self, request):
        from apps.core.services.monitoring import last_upload_expression
        return super().get_queryset(request).annotate(last_upload=last_upload_expression())

    @admin.display(description="Upload gần nhất", ordering="last_upload")
    def last_upload_display(self, obj):
        from django.utils import timezone
        from django.utils.html import format_html
        from apps.core.services.monitoring import is_stale

        if obj.last_upload is None:
            text = "chưa upload"
        else:
            text = timezone.localtime(obj.last_upload).strftime("%d/%m %H:%M")
        if obj.is_active and is_stale(obj.last_upload):
            return format_html(
                '<span style="background:#dc2626;color:#fff;padding:2px 6px;border-radius:4px;font-weight:600;">🔴 {}</span>',
                text,
            )
        return text

    def changelist_view(self, request, extra_context=None):
        from django.contrib import messages
        from django.utils.html import format_html
        from apps.core.services.monitoring import stale_profiles

        stale = stale_profiles()
        if stale:
            names = ", ".join(p.profile_name for p in stale[:30])
            more = f" (và {len(stale) - 30} profile khác)" if len(stale) > 30 else ""
            self.message_user(
                request,
                format_html(
                    "🔴 {} profile không upload quá 24h: {}{}",
                    len(stale), names, more,
                ),
                level=messages.ERROR,
            )
        return super().changelist_view(request, extra_context=extra_context)

    @admin.action(description="Reset cửa sổ 24h về 0 cho profile đã chọn")
    def reset_daily_counters(self, request, queryset):
        updated = queryset.update(videos_today=0, window_started_at=None)
        self.message_user(request, f"Reset cửa sổ upload cho {updated} profile.")


# ── Gemini API Key ─────────────────────────────────────────────────────

@admin.register(GeminiAPIKey)
class GeminiAPIKeyAdmin(DeleteActionMixin, admin.ModelAdmin):
    list_per_page = 20
    list_display = ["masked_key", "is_active", "usage_display", "last_used_at", "created_at", "delete_button"]
    list_filter = ["is_active"]
    list_editable = ["is_active"]
    search_fields = ["api_key"]
    actions = ["reset_usage_counters"]

    @admin.display(description="API Key")
    def masked_key(self, obj):
        return obj.api_key[:10] + "..." if len(obj.api_key) > 10 else "***"

    @admin.display(description="Usage")
    def usage_display(self, obj):
        used = obj.daily_usage_count
        limit = obj.daily_usage_limit
        if used >= limit:
            return f"🔴 {used}/{limit} EXHAUSTED"
        if used >= limit * 0.8:
            return f"🟡 {used}/{limit}"
        return f"🟢 {used}/{limit}"

    @admin.action(description="Reset daily usage counters to 0")
    def reset_usage_counters(self, request, queryset):
        updated = queryset.update(daily_usage_count=0)
        self.message_user(request, f"Reset counters for {updated} key(s).")


# ── Video ──────────────────────────────────────────────────────────────

@admin.register(Video)
class VideoAdmin(DeleteActionMixin, admin.ModelAdmin):
    list_per_page = 20
    list_display = [
        "video_id", "youtube_channel", "status_badge",
        "uploaded_to_profile", "retry_count", "created_at", "delete_button"
    ]
    list_filter = ["status", "youtube_channel__topic", "created_at"]
    search_fields = ["video_id", "youtube_channel__name"]
    autocomplete_fields = ["youtube_channel", "uploaded_to_profile"]
    readonly_fields = ["retry_count", "error_log"]
    actions = ["retry_distribution"]

    @admin.display(description="Status")
    def status_badge(self, obj):
        emoji = {
            "pending": "⏳",
            "splitting": "✂️",
            "split": "📦",
            "processing": "🔄",
            "uploaded": "✅",
            "failed": "❌",
        }
        return f"{emoji.get(obj.status, '')} {obj.status}"

    @admin.action(description="Re-enqueue selected videos for distribution")
    def retry_distribution(self, request, queryset):
        from apps.core.tasks.distribute import distribute_video

        count = 0
        for video in queryset.filter(status__in=["pending", "failed", "split"]):
            video.status = Video.Status.PENDING
            video.retry_count = 0
            video.error_log = None
            video.save(update_fields=["status", "retry_count", "error_log"])
            distribute_video.delay(str(video.id))
            count += 1

        self.message_user(request, f"Re-enqueued {count} video(s) for distribution.")


# ── System Config ────────────────────────────────────────────────────────

@admin.register(SystemConfig)
class SystemConfigAdmin(DeleteActionMixin, admin.ModelAdmin):
    list_per_page = 20
    list_display = ["key", "value", "created_at", "delete_button"]
    search_fields = ["key"]
    list_editable = ["value"]


# ── Local Batch Upload ────────────────────────────────────────────────────────

@admin.register(LocalBatchJob)
class LocalBatchJobAdmin(admin.ModelAdmin):
    list_per_page = 20
    list_display = ["label", "topic", "status", "progress_display", "total_videos", "uploaded_count", "failed_count", "created_at", "open_detail_btn"]
    list_filter = ["status", "topic"]
    search_fields = ["label"]
    readonly_fields = ["status", "total_videos", "uploaded_count", "failed_count", "started_at", "finished_at"]

    @admin.display(description="Tiến độ")
    def progress_display(self, obj):
        pct = obj.progress_pct
        color = "#10b981" if pct == 100 else "#6366f1"
        return format_html(
            '<div style="display:flex;align-items:center;gap:8px;">'
            '<div style="width:80px;background:#2a2a3e;border-radius:99px;height:6px;overflow:hidden;">'
            '<div style="width:{}%;background:{};height:100%;border-radius:99px;"></div>'
            '</div><span style="font-size:0.8rem;color:#94a3b8;">{}/{}</span></div>',
            pct, color, obj.uploaded_count, obj.total_videos
        )

    @admin.display(description="")
    def open_detail_btn(self, obj):
        url = reverse("admin:local-batch-page")
        return format_html(
            '<a href="{}" style="background:#6366f1;color:#fff;padding:4px 12px;'
            'border-radius:6px;text-decoration:none;font-size:0.78rem;">Xem UI</a>',
            url
        )

    def get_urls(self):
        from django.urls import path
        urls = super().get_urls()
        custom_urls = [
            path(
                "batch-upload/",
                self.admin_site.admin_view(self.batch_upload_page),
                name="local-batch-page",
            ),
        ]
        return custom_urls + urls

    def batch_upload_page(self, request):
        from django.shortcuts import render
        from django.utils import timezone
        today_str = timezone.now().strftime("%d/%m/%Y")
        context = {
            **self.admin_site.each_context(request),
            "title": "📁 Local Batch Upload",
            "topics": Topic.objects.all().order_by("name"),
            "today": today_str,
            "opts": self.model._meta,
        }
        return render(request, "admin/core/local_batch/index.html", context)


@admin.register(LocalBatchVideo)
class LocalBatchVideoAdmin(admin.ModelAdmin):
    list_per_page = 30
    list_display = ["original_filename", "batch", "status", "assigned_profile", "uploaded_to_profile", "uploaded_at"]
    list_filter = ["status", "batch__topic"]
    search_fields = ["original_filename", "batch__label"]
    readonly_fields = ["r2_url", "r2_key", "error_log", "uploaded_at"]


# ── YouTube Shorts Campaign ──────────────────────────────────────────────────

@admin.register(ShortsBatchJob)
class ShortsBatchJobAdmin(admin.ModelAdmin):
    list_per_page = 20
    list_display = ["label", "status", "upload_time", "progress_display", "total_videos", "uploaded_count", "failed_count", "created_at", "open_ui_btn"]
    list_filter = ["status", "upload_time"]
    search_fields = ["label", "channel_url"]
    readonly_fields = ["status", "total_videos", "uploaded_count", "failed_count", "started_at", "finished_at"]
    filter_horizontal = ["profiles"]

    @admin.display(description="Tiến độ")
    def progress_display(self, obj):
        pct = obj.progress_pct
        color = "#10b981" if pct == 100 else "#6366f1"
        return format_html(
            '<div style="display:flex;align-items:center;gap:8px;">'
            '<div style="width:80px;background:#2a2a3e;border-radius:99px;height:6px;overflow:hidden;">'
            '<div style="width:{}%;background:{};height:100%;border-radius:99px;"></div>'
            '</div><span style="font-size:0.8rem;color:#94a3b8;">{}/{}</span></div>',
            pct, color, obj.uploaded_count, obj.total_videos
        )

    @admin.display(description="")
    def open_ui_btn(self, obj):
        url = reverse("admin:shorts-campaign-page")
        return format_html(
            '<a href="{}" style="background:#6366f1;color:#fff;padding:4px 12px;'
            'border-radius:6px;text-decoration:none;font-size:0.78rem;">Mở UI Campaign</a>',
            url
        )

    def changelist_view(self, request, extra_context=None):
        from django.contrib import messages
        url = reverse("admin:shorts-campaign-page")
        messages.info(
            request,
            format_html('🎬 <strong>Màn hình giao diện Campaign mới:</strong> <a href="{}" style="color:#6366f1;font-weight:bold;text-decoration:underline;">Click vào đây để mở Giao diện Màn hình Campaign YouTube Shorts</a>', url)
        )
        return super().changelist_view(request, extra_context=extra_context)

    def get_urls(self):
        from django.urls import path
        urls = super().get_urls()
        custom_urls = [
            path(
                "shorts-campaign/",
                self.admin_site.admin_view(self.shorts_campaign_page),
                name="shorts-campaign-page",
            ),
        ]
        return custom_urls + urls

    def shorts_campaign_page(self, request):
        from django.shortcuts import render
        context = {
            **self.admin_site.each_context(request),
            "title": "🎬 YouTube Shorts Campaign",
            "profiles": TikTokProfile.objects.filter(is_active=True, vps__is_active=True).select_related("vps"),
            "opts": self.model._meta,
        }
        return render(request, "admin/core/shorts_batch/index.html", context)



@admin.register(ShortsBatchVideo)
class ShortsBatchVideoAdmin(admin.ModelAdmin):
    list_per_page = 30
    list_display = ["title", "batch", "status", "assigned_profile", "uploaded_to_profile", "uploaded_at"]
    list_filter = ["status"]
    search_fields = ["title", "youtube_video_id", "batch__label"]
    readonly_fields = ["r2_url", "r2_key", "error_log", "uploaded_at"]

