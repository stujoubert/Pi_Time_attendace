"""
routes/hik_push.py
Endpoint Hikvision terminals POST to (HTTP Listening / HTTP host notification).

    POST /hik/push/<token>

No login: the device can't hold a session. The per-device token in the URL is
the credential. Unknown tokens get 404 so the URL space can't be probed.
A recognised device gets HTTP 200 even for events we ignore — a non-200 makes
the terminal keep re-sending them. Only a storage failure returns 500, so a
real punch is retried rather than lost.
"""
import json
import logging

from flask import Blueprint, request, abort

from services.hik_push import device_for_token, extract_payloads, handle_payload, log_push

log = logging.getLogger(__name__)

bp = Blueprint("hik_push", __name__, url_prefix="/hik")


@bp.route("/push/<token>", methods=["POST", "PUT", "GET"])
def receive(token):
    device = device_for_token(token)
    if not device:
        abort(404)

    if request.method == "GET":
        # Lets you open the URL in a browser to confirm the route is reachable.
        return "OK", 200

    payloads = extract_payloads(request)

    if not payloads:
        raw = (request.get_data(cache=True) or b"")[:4000].decode("utf-8", errors="replace")
        log_push(device["id"], None, "unparsed", raw)
        log.warning(f"[PUSH] device {device['id']}: could not parse body "
                    f"(content-type={request.content_type}, {request.content_length} bytes)")
        return "OK", 200

    failed = False
    for p in payloads:
        event_type = str(p.get("eventType") or "")
        if not device["active"]:
            result = "ignored:device-inactive"
        else:
            try:
                result = handle_payload(device["id"], p)
            except Exception as e:
                # e.g. database locked. Answer 500 so the terminal re-sends;
                # the unique index makes the retry harmless.
                log.exception(f"[PUSH] device {device['id']}: store failed")
                result = f"error:{e}"
                failed = True
        log_push(device["id"], event_type, result, json.dumps(p, ensure_ascii=False))

    return ("ERROR", 500) if failed else ("OK", 200)
