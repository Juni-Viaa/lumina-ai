"""
views.py — Endpoint API monitoring penggunaan token, riwayat permintaan, grafik, dan streaming SSE.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta

from django.db.models import Sum, Count, Q
from django.http import StreamingHttpResponse
from django.utils import timezone
from rest_framework import generics, permissions, status
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from core.renderers import ServerSentEventRenderer, sse_streaming_response
from . import config
from .models import UserRequestLog, UserTokenUsage
from .permissions import IsAdminUserRole
from .serializers import UserRequestLogSerializer, UserTokenUsageSerializer
from .services import get_user_usage_summary, get_aggregated_token_usage_summary

logger = logging.getLogger(__name__)


class MyTokenUsageSummaryView(APIView):
    """
    GET /api/monitoring/my-summary/
    Ringkasan penggunaan token dan batasan untuk user yang sedang login.
    Dapat diakses oleh seluruh user yang terautentikasi.
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        summary = get_user_usage_summary(request.user)
        return Response(summary)


class MyTokenUsageStreamView(APIView):
    """
    GET /api/monitoring/my-summary/stream/
    Server-Sent Events (SSE) endpoint untuk pembaruan real-time ringkasan kuota dan rate limit pengguna yang login.
    Dapat diakses oleh seluruh user yang terautentikasi (mahasiswa & admin).
    """

    permission_classes = [permissions.IsAuthenticated]
    renderer_classes = [ServerSentEventRenderer, JSONRenderer]

    def get(self, request, *args, **kwargs):
        user = request.user

        def event_stream():
            try:
                # Stream selama ~45 detik (30 iterasi * 1.5 detik), browser EventSource akan auto-reconnect
                for _ in range(30):
                    summary = get_user_usage_summary(user)
                    yield f"data: {json.dumps({'type': 'usage_update', 'data': summary})}\n\n"
                    yield ": keep-alive\n\n"
                    time.sleep(1.5)
            except (GeneratorExit, ConnectionResetError, BrokenPipeError):
                logger.info("Client disconnected from my-summary stream for user %s", user.id)

        return sse_streaming_response(event_stream())


class TokenUsageSummaryView(APIView):
    """
    GET /api/monitoring/summary/
    Ringkasan penggunaan token (total input, output, requests, active users, per user breakdown).
    Khusus administrator.
    """

    permission_classes = [IsAdminUserRole]

    def get(self, request):
        today = timezone.localdate()
        date_str = request.query_params.get("date")
        start_date_str = request.query_params.get("start_date")
        end_date_str = request.query_params.get("end_date")
        user_id = request.query_params.get("user_id")

        qs = UserTokenUsage.objects.filter(deleted_at__isnull=True).select_related("user")

        if start_date_str and end_date_str:
            try:
                start_date = datetime.strptime(start_date_str, "%Y-%m-%d").date()
                end_date = datetime.strptime(end_date_str, "%Y-%m-%d").date()
                qs = qs.filter(date__gte=start_date, date__lte=end_date)
            except ValueError:
                return Response(
                    {"detail": "Format start_date atau end_date tidak valid (gunakan YYYY-MM-DD)."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        elif date_str:
            try:
                target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
                qs = qs.filter(date=target_date)
            except ValueError:
                return Response(
                    {"detail": "Format date tidak valid (gunakan YYYY-MM-DD)."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        else:
            # Default hari ini
            qs = qs.filter(date=today)

        if user_id:
            qs = qs.filter(user_id=user_id)

        summary = get_aggregated_token_usage_summary(qs, date_str or str(today))
        return Response(summary)


class MonitoringChartsView(APIView):
    """
    GET /api/monitoring/charts/
    Tren penggunaan token dan request harian untuk grafik visualisasi.
    Khusus administrator.
    """

    permission_classes = [IsAdminUserRole]

    def get(self, request):
        today = timezone.localdate()
        try:
            days = min(90, max(1, int(request.query_params.get("days", 7))))
        except (ValueError, TypeError):
            days = 7

        user_id = request.query_params.get("user_id")
        start_date = today - timedelta(days=days - 1)

        qs = UserTokenUsage.objects.filter(
            date__gte=start_date,
            date__lte=today,
            deleted_at__isnull=True,
        ).select_related("user")

        if user_id:
            qs = qs.filter(user_id=user_id)

        # Kelompokkan per tanggal
        daily_map: dict[str, dict] = {}
        curr = start_date
        while curr <= today:
            d_str = str(curr)
            daily_map[d_str] = {
                "date": d_str,
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "request_count": 0,
            }
            curr += timedelta(days=1)

        for u in qs:
            d_str = str(u.date)
            if d_str in daily_map:
                daily_map[d_str]["input_tokens"] += u.input_tokens
                daily_map[d_str]["output_tokens"] += u.output_tokens
                daily_map[d_str]["total_tokens"] += u.total_tokens
                daily_map[d_str]["request_count"] += u.request_count

        daily_trends = list(daily_map.values())

        # Top users by total tokens in this period
        user_aggregates = (
            qs.values("user__id", "user__username", "user__email", "user__role")
            .annotate(
                tokens=Sum("total_tokens"),
                reqs=Sum("request_count"),
                inputs=Sum("input_tokens"),
                outputs=Sum("output_tokens"),
            )
            .order_by("-tokens")[:10]
        )

        top_users = [
            {
                "user_id": item["user__id"],
                "username": item["user__username"],
                "email": item["user__email"],
                "role": item["user__role"],
                "total_tokens": item["tokens"] or 0,
                "request_count": item["reqs"] or 0,
                "input_tokens": item["inputs"] or 0,
                "output_tokens": item["outputs"] or 0,
            }
            for item in user_aggregates
        ]

        return Response({
            "period_days": days,
            "start_date": str(start_date),
            "end_date": str(today),
            "daily_trends": daily_trends,
            "top_users": top_users,
        })


class QueryLogsListView(generics.ListAPIView):
    """
    GET /api/monitoring/query-logs/
    Daftar log request seluruh pengguna, terurut dari yang terbaru.
    Khusus administrator.
    """

    permission_classes = [IsAdminUserRole]
    serializer_class = UserRequestLogSerializer

    def get_queryset(self):
        qs = (
            UserRequestLog.objects.filter(deleted_at__isnull=True)
            .select_related("user", "query")
            .order_by("-created_at")
        )

        user_id = self.request.query_params.get("user_id")
        if user_id:
            qs = qs.filter(user_id=user_id)

        status_code = self.request.query_params.get("status_code")
        if status_code:
            qs = qs.filter(status_code=status_code)

        date_str = self.request.query_params.get("date")
        if date_str:
            try:
                target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
                qs = qs.filter(created_at__date=target_date)
            except ValueError:
                pass

        return qs


class QueryLogsStreamView(APIView):
    """
    GET /api/monitoring/query-logs/stream/
    Server-Sent Events (SSE) endpoint untuk pembaruan real-time seluruh aktivitas query pengguna.
    Khusus administrator.
    """

    permission_classes = [IsAdminUserRole]
    renderer_classes = [ServerSentEventRenderer, JSONRenderer]

    def get(self, request, *args, **kwargs):
        def event_stream():
            last_id = (
                UserRequestLog.objects.order_by("-id").values_list("id", flat=True).first()
                or 0
            )

            # Stream selama ~45 detik (30 iterasi * 1.5 detik), browser EventSource akan auto-reconnect
            for _ in range(30):
                new_logs = list(
                    UserRequestLog.objects.filter(id__gt=last_id, deleted_at__isnull=True)
                    .select_related("user", "query")
                    .order_by("id")
                )
                if new_logs:
                    for log in new_logs:
                        last_id = max(last_id, log.id)
                        data = UserRequestLogSerializer(log).data
                        yield f"data: {json.dumps({'type': 'new_log', 'data': data})}\n\n"

                yield ": keep-alive\n\n"
                time.sleep(1.5)

        return sse_streaming_response(event_stream())


class RequestLogDeleteView(APIView):
    """
    DELETE /api/monitoring/request-logs/{id}/
    Soft-delete satu request log. Khusus administrator.
    """

    permission_classes = [IsAdminUserRole]

    def delete(self, request, id):
        try:
            log = UserRequestLog.objects.get(id=id, deleted_at__isnull=True)
            log.deleted_at = timezone.now()
            log.save()
            return Response({"detail": "Request log berhasil dihapus."})
        except UserRequestLog.DoesNotExist:
            return Response(
                {"detail": "Request log tidak ditemukan."},
                status=status.HTTP_404_NOT_FOUND,
            )


class RequestLogBulkDeleteView(APIView):
    """
    POST /api/monitoring/request-logs/bulk-delete/
    Soft-delete multiple request logs berdasarkan kriteria (user, date, status_code).
    Khusus administrator.
    """

    permission_classes = [IsAdminUserRole]

    def post(self, request):
        qs = UserRequestLog.objects.filter(deleted_at__isnull=True)

        user_id = request.data.get("user_id")
        if user_id:
            qs = qs.filter(user_id=user_id)

        status_code = request.data.get("status_code")
        if status_code:
            qs = qs.filter(status_code=status_code)

        date_str = request.data.get("date")
        if date_str:
            try:
                target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
                qs = qs.filter(created_at__date=target_date)
            except ValueError:
                return Response(
                    {"detail": "Format date tidak valid (gunakan YYYY-MM-DD)."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        count = qs.count()
        qs.update(deleted_at=timezone.now())
        return Response({
            "detail": f"{count} request log berhasil dihapus.",
            "deleted_count": count,
        })


class UserTokenUsageResetView(APIView):
    """
    POST /api/monitoring/token-usage/{user_id}/reset/
    Soft-delete token usage record untuk user tertentu (reset kuota).
    Khusus administrator.
    """

    permission_classes = [IsAdminUserRole]

    def post(self, request, user_id):
        date_str = request.data.get("date")
        if not date_str:
            date_str = str(timezone.localdate())

        try:
            target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            return Response(
                {"detail": "Format date tidak valid (gunakan YYYY-MM-DD)."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            usage = UserTokenUsage.objects.get(
                user_id=user_id,
                date=target_date,
                deleted_at__isnull=True,
            )
            usage.deleted_at = timezone.now()
            usage.save()
            return Response({
                "detail": f"Token usage untuk user {user_id} pada {date_str} berhasil di-reset.",
                "user_id": user_id,
                "date": date_str,
            })
        except UserTokenUsage.DoesNotExist:
            return Response(
                {"detail": f"Token usage tidak ditemukan untuk user {user_id} pada {date_str}."},
                status=status.HTTP_404_NOT_FOUND,
            )
