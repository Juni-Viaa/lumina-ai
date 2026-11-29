"""
renderers.py — Custom DRF renderers for Lumina.
"""

import json
from django.http import StreamingHttpResponse
from rest_framework.renderers import BaseRenderer


def sse_streaming_response(generator) -> StreamingHttpResponse:
    """Helper untuk membungkus SSE generator ke dalam StreamingHttpResponse dengan header standar anti-buffering."""
    response = StreamingHttpResponse(generator, content_type="text/event-stream")
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response


class ServerSentEventRenderer(BaseRenderer):
    """Renderer for Server-Sent Events (SSE) streaming endpoints.

    Allows DRF content negotiation to succeed when clients send
    Accept: text/event-stream.
    """

    media_type = "text/event-stream"
    format = "event-stream"
    charset = "utf-8"

    def render(self, data, accepted_media_type=None, renderer_context=None):
        if data is None:
            return b""
        if isinstance(data, bytes):
            return data
        if isinstance(data, str):
            return data.encode("utf-8")
        return json.dumps(data).encode("utf-8")
