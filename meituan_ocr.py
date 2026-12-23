#!/usr/bin/env python3
"""OCR 后端：优先 RapidOCR（PaddleOCR 模型 + ONNX Runtime，CPU 可跑，Windows/macOS/Linux 通用）。

装法：pip install rapidocr-onnxruntime
macOS 上若没有 RapidOCR，可退回系统 Vision（meituan_ocr.swift）。

返回格式：[(x1, y1, x2, y2, 文字), ...]，按从上到下、从左到右排序。
默认配置已针对游戏区里小字号的 "+10" 徽标调过参数；accurate=True 时保留更大分辨率，速度较慢。
"""
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
VISION_SRC = os.path.join(HERE, "meituan_ocr.swift")
TMP = os.path.join(tempfile.gettempdir(), "meituan_coins")
VISION_BIN = os.path.join(TMP, "ocr_vision")

_engines = {}
_backend = None
_has_rapid = None


def has_rapidocr():
    global _has_rapid
    if _has_rapid is None:
        try:
            import rapidocr_onnxruntime  # noqa: F401
            _has_rapid = True
        except Exception:
            _has_rapid = False
    return _has_rapid


def _engine(accurate):
    from rapidocr_onnxruntime import RapidOCR
    key = "accurate" if accurate else "fast"
    if key not in _engines:
        if accurate:
            _engines[key] = RapidOCR(det_limit_side_len=2408, det_limit_type="min",
                                     det_db_thresh=0.2, det_db_box_thresh=0.3)
        else:
            # 1600 能稳定检出 "+10" 小徽标，速度约为 2408 的一半
            _engines[key] = RapidOCR(det_limit_side_len=1600, det_limit_type="min",
                                     det_db_thresh=0.2, det_db_box_thresh=0.3)
    return _engines[key]


def _vision_bin():
    os.makedirs(TMP, exist_ok=True)
    if not os.path.exists(VISION_BIN) or os.path.getmtime(VISION_BIN) < os.path.getmtime(VISION_SRC):
        subprocess.run(["swiftc", "-O", VISION_SRC, "-o", VISION_BIN], check=True)
    return VISION_BIN


def backend_name():
    global _backend
    if _backend:
        return _backend
    if has_rapidocr():
        _backend = "RapidOCR (PaddleOCR 模型, ONNX, CPU)"
    elif sys.platform == "darwin":
        _backend = "macOS Vision（备用，建议 pip install rapidocr-onnxruntime）"
    else:
        _backend = None
    return _backend


def _vision_recognize(path):
    out = subprocess.run([_vision_bin(), path], capture_output=True, text=True, check=True).stdout
    lines = []
    for row in out.splitlines():
        box, _, text = row.partition("\t")
        try:
            x1, y1, x2, y2 = map(int, box.split(","))
        except ValueError:
            continue
        if text.strip():
            lines.append((x1, y1, x2, y2, text.strip()))
    return lines


def recognize(path, w, h, accurate=False):
    """识别图片，返回 [(x1, y1, x2, y2, text)]。"""
    try:
        res, _ = _engine(accurate)(path)
    except Exception:
        if sys.platform != "darwin":
            if not has_rapidocr():
                raise RuntimeError("没有 OCR 后端：请先 pip install rapidocr-onnxruntime")
            raise
        # 没有 RapidOCR 或本次推理失败时，macOS 上退回系统 Vision
        lines = _vision_recognize(path)
    else:
        lines = []
        for box, text, _score in res or []:
            xs = [p[0] for p in box]
            ys = [p[1] for p in box]
            text = text.strip()
            if text:
                lines.append((int(min(xs)), int(min(ys)), int(max(xs)), int(max(ys)), text))
    lines.sort(key=lambda l: (l[1], l[0]))
    return lines
