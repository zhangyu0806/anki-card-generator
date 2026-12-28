"""仅在当前进程处理请求时保留步骤和页码，不保留题目或文件信息。"""

from functools import wraps
import hashlib
import re
from threading import Lock

from flask import Blueprint, jsonify, request


batch_progress = Blueprint("batch_progress", __name__)
_active = {}
_lock = Lock()


class _Stopped(Exception):
    pass


@batch_progress.after_app_request
def tag_result(response):
    """给网页的制卡、校对和自测结果附上请求号和实际返回字节的摘要。"""
    key = request.headers.get("X-Anki-Batch")
    if (key and request.method == "POST" and request.blueprint != batch_progress.name
            and response.status_code == 200 and not response.is_streamed
            and (response.is_json or (request.endpoint == "pdf_page" and response.mimetype == "image/png"))
            and re.fullmatch(r"[0-9a-f]{32}", key)):
        response.headers["X-Anki-Batch"] = key
        response.headers["X-Anki-Result-SHA256"] = hashlib.sha256(response.get_data()).hexdigest()
        response.cache_control.no_store = True
    return response


def track_batch(view):
    @wraps(view)
    def tracked(*args, **kwargs):
        key = request.headers.get("X-Anki-Batch")
        if key is None:
            return view(*args, **kwargs)
        if not re.fullmatch(r"[0-9a-f]{32}", key):
            return jsonify(error="批次编号无效，请刷新重试。"), 400
        state = {"stage": "receiving"}
        with _lock:
            if key in _active:
                return jsonify(error="该批次仍在处理，请稍后重试。"), 409
            _active[key] = state

        def progress(**fields):
            with _lock:
                if state.get("stopped"):
                    raise _Stopped
                if "stage" in fields and fields["stage"] != state["stage"]:
                    # 筛选序号只在本轮有效，不能带进下一份 PDF 或旧版对照。
                    state.pop("item", None)
                    state.pop("items", None)
                state.update(fields)

        try:
            return view(*args, progress=progress, **kwargs)
        except _Stopped:
            return jsonify(error="已停止本次处理，未生成新文件。"), 409
        finally:
            with _lock:
                del _active[key]

    return tracked


@batch_progress.post("/batch/progress", defaults={"stop": False})
@batch_progress.post("/batch/stop", defaults={"stop": True})
def status(stop):
    key = request.headers.get("X-Anki-Batch")
    with _lock:
        state = _active.get(key)
        if stop:
            # 文件开始发布后不能再承诺取消。和最后一次检查共用一把锁。
            if state and state["stage"] != "publishing":
                state["stopped"] = True
            data = {"stopped": bool(state and state.get("stopped"))}
        else:
            data = dict(state) if state else {}
    response = jsonify(data)
    response.cache_control.no_store = True
    return response
