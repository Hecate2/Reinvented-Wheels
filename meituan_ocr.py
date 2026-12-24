#!/usr/bin/env python3
"""OCR 后端：优先 RapidOCR（PaddleOCR 模型 + ONNX Runtime，CPU 可跑，Windows/macOS/Linux 通用）。

装法：pip install rapidocr-onnxruntime
macOS 上若没有 RapidOCR，可退回系统 Vision（meituan_ocr.swift）。

返回格式：[(x1, y1, x2, y2, 文字), ...]，按从上到下、从左到右排序。
默认配置已针对游戏区里小字号的 "+10" 徽标调过参数；accurate=True 时保留更大分辨率，速度较慢。

性能说明：
- recognize() 可直接接收 PNG bytes，配合 adb exec-out 内存截图，避免截图落盘。
- 识别阶段（rec）的多个 batch 在线程池里并行提交给同一个 ONNX Session，
  输入、模型、前后处理与串行版本完全一致，只是隐藏了多 batch 的等待时间。
- prewarm() 可在脚本启动/导航时后台加载模型并预热，隐藏首次 OCR 的初始化耗时。
"""
import os
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
VISION_SRC = os.path.join(HERE, "meituan_ocr.swift")
TMP = os.path.join(tempfile.gettempdir(), "meituan_coins")
VISION_BIN = os.path.join(TMP, "ocr_vision")

_engines = {}
_engine_lock = threading.Lock()
_prewarm_lock = threading.Lock()
_prewarm_started = False
_rec_executor = None
_rec_executor_lock = threading.Lock()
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


def _get_rec_executor(workers):
    global _rec_executor
    with _rec_executor_lock:
        if _rec_executor is None:
            _rec_executor = ThreadPoolExecutor(
                max_workers=workers, thread_name_prefix="rapid-rec"
            )
        return _rec_executor


class _ParallelTextRecognizer:
    """与 TextRecognizer 完全相同的 batch 计算，仅把不同 batch 并行执行。

    TextRecognizer.__call__ 会按宽高比排序后每 rec_batch_num 条组成一个 batch，
    batch 之间互相独立；这里保持排序、padding、模型输入与 postprocess 原样不变，
    只并行调用 ONNX Session.run，并按原来的下标写回结果。
    """

    def __init__(self, rec, executor, workers):
        self.rec = rec
        self.executor = executor
        self.workers = workers

    def __call__(self, img_list, return_word_box=False):
        import numpy as np

        rec = self.rec
        if isinstance(img_list, np.ndarray):
            img_list = [img_list]
        if not img_list:
            return [], 0.0

        width_list = [img.shape[1] / float(img.shape[0]) for img in img_list]
        indices = np.argsort(np.array(width_list))

        img_num = len(img_list)
        rec_res = [("", 0.0)] * img_num
        batch_num = rec.rec_batch_num
        batches = [
            (beg, min(img_num, beg + batch_num))
            for beg in range(0, img_num, batch_num)
        ]

        def run_batch(beg, end):
            imgC, imgH, imgW = rec.rec_image_shape[:3]
            max_wh_ratio = imgW / imgH
            wh_ratio_list = []
            for ino in range(beg, end):
                h, w = img_list[indices[ino]].shape[0:2]
                wh_ratio = w * 1.0 / h
                max_wh_ratio = max(max_wh_ratio, wh_ratio)
                wh_ratio_list.append(wh_ratio)

            norm_img_batch = []
            for ino in range(beg, end):
                norm_img = rec.resize_norm_img(
                    img_list[indices[ino]], max_wh_ratio
                )
                norm_img_batch.append(norm_img[np.newaxis, :])
            norm_img_batch = np.concatenate(norm_img_batch).astype(np.float32)

            import time
            start = time.time()
            preds = rec.session(norm_img_batch)[0]
            rec_result = rec.postprocess_op(
                preds,
                return_word_box,
                wh_ratio_list=wh_ratio_list,
                max_wh_ratio=max_wh_ratio,
            )
            return beg, rec_result, time.time() - start

        if self.workers <= 1 or len(batches) == 1:
            results = [run_batch(beg, end) for beg, end in batches]
            elapse = sum(r[2] for r in results)
        else:
            futures = [
                self.executor.submit(run_batch, beg, end)
                for beg, end in batches
            ]
            results = [f.result() for f in futures]
            elapse = sum(r[2] for r in results)

        for beg, rec_result, _ in results:
            for rno, one_res in enumerate(rec_result):
                rec_res[indices[beg + rno]] = one_res
        return rec_res, elapse


def _wrap_parallel_rec(engine):
    """给 RapidOCR 的识别器套上并行 batch 包装；环境不匹配时保持原样。"""
    try:
        rec = engine.text_rec
        for attr in ("session", "postprocess_op", "rec_batch_num",
                     "rec_image_shape", "resize_norm_img"):
            if not hasattr(rec, attr):
                return engine
        cpus = os.cpu_count() or 2
        workers = 1 if cpus <= 1 else min(4, max(2, cpus // 2))
        if workers <= 1:
            return engine
        engine.text_rec = _ParallelTextRecognizer(
            rec, _get_rec_executor(workers), workers
        )
    except Exception:
        pass
    return engine


def _engine(accurate):
    from rapidocr_onnxruntime import RapidOCR
    key = "accurate" if accurate else "fast"
    with _engine_lock:
        if key not in _engines:
            if accurate:
                engine = RapidOCR(det_limit_side_len=2408, det_limit_type="min",
                                  det_db_thresh=0.2, det_db_box_thresh=0.3)
            else:
                # 1600 能稳定检出 "+10" 小徽标，速度约为 2408 的一半
                engine = RapidOCR(det_limit_side_len=1600, det_limit_type="min",
                                  det_db_thresh=0.2, det_db_box_thresh=0.3)
            _engines[key] = _wrap_parallel_rec(engine)
        return _engines[key]


def prewarm(accurate=False, width=1080, height=2408):
    """后台加载 RapidOCR 模型并按屏幕尺寸预热检测/识别（失败不影响后续按需加载）。"""
    if not has_rapidocr():
        return
    global _prewarm_started
    with _prewarm_lock:
        if _prewarm_started:
            return
        _prewarm_started = True

    def run():
        try:
            engine = _engine(accurate)
            try:
                import numpy as np
                # 用全屏尺寸的空白图预热检测形状，避免首次整套 OCR 再付一次初始化开销
                blank = np.zeros((max(64, int(height)), max(64, int(width)), 3),
                                 dtype=np.uint8)
                engine(blank)
            except Exception:
                pass
        except Exception:
            pass

    threading.Thread(target=run, name="ocr-prewarm", daemon=True).start()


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


def _vision_temp_file(data):
    os.makedirs(TMP, exist_ok=True)
    fd, path = tempfile.mkstemp(prefix="ocr_input_", suffix=".png", dir=TMP)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    return path


def recognize(source, w, h, accurate=False):
    """识别图片，返回 [(x1, y1, x2, y2, text)]。

    source 可以是图片路径（str/Path）或 PNG bytes（内存截图）。
    """
    vision_path = None
    temp_path = None
    try:
        res, _ = _engine(accurate)(source)
    except Exception:
        if sys.platform != "darwin":
            if not has_rapidocr():
                raise RuntimeError("没有 OCR 后端：请先 pip install rapidocr-onnxruntime")
            raise
        # 没有 RapidOCR 或本次推理失败时，macOS 上退回系统 Vision
        if isinstance(source, (bytes, bytearray)):
            temp_path = _vision_temp_file(bytes(source))
            vision_path = temp_path
        else:
            vision_path = source
        try:
            lines = _vision_recognize(vision_path)
        finally:
            if temp_path:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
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
