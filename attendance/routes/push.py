# -*- coding: utf-8 -*-
"""Web Push endpoints: hand the browser the VAPID public key, store/remove a
subscription, and send a test notification to the current user."""

from flask import Blueprint, request, session, jsonify
from authz import login_required
from services import push as push_svc

bp = Blueprint("push", __name__, url_prefix="/push")


@bp.route("/key")
@login_required
def vapid_key():
    key = push_svc.get_vapid_public_key()
    if not key:
        return jsonify({"ok": False, "error": "push_unavailable"}), 503
    return jsonify({"ok": True, "key": key})


@bp.route("/subscribe", methods=["POST"])
@login_required
def subscribe():
    sub = request.get_json(silent=True)
    if not sub or "endpoint" not in sub:
        return jsonify({"ok": False, "error": "bad_subscription"}), 400
    ok = push_svc.save_subscription(session.get("account_id"),
                                    session.get("employee_id"), sub)
    return jsonify({"ok": bool(ok)})


@bp.route("/unsubscribe", methods=["POST"])
@login_required
def unsubscribe():
    data = request.get_json(silent=True) or {}
    endpoint = data.get("endpoint")
    if endpoint:
        push_svc.delete_subscription(endpoint)
    return jsonify({"ok": True})


@bp.route("/test", methods=["POST"])
@login_required
def test():
    emp_id = session.get("employee_id")
    if not emp_id:
        return jsonify({"ok": False, "error": "no_employee"}), 400
    sent = push_svc.send_to_employee(emp_id, {
        "title": "Recordatorios activados",
        "body": "Recibirás avisos para registrar tu entrada y salida.",
        "url": "/gps/checkin", "tag": "test"})
    return jsonify({"ok": sent > 0, "sent": sent})
