"""
سرویس OCR فارسی با PaddleOCR برای خواندن نام کتاب‌ها از روی عکس قفسه.

تغییرات نسبت به نسخه‌ی قبل:
- مدل فارسی PaddleOCR متن را «به ترتیب بصری» برمی‌گرداند (مثلاً «سال» → «لاس»)؛
  اینجا به ترتیب منطقی برمی‌گردانیم (عددها و لاتین سالم می‌مانند، پرانتزها آینه می‌شوند).
- مدل و همه‌ی اجراها روی «یک thread اختصاصی» انجام می‌شوند: Django runserver برای هر درخواست
  یک thread جدید می‌سازد و predictor پدل thread-safe نیست؛ این باعث خطا از درخواست دوم به بعد می‌شد.
- اگر اجرا خطا داد، مدل یک‌بار از نو ساخته می‌شود و دوباره تلاش می‌کنیم.
- عکس به ترتیب BGR به PaddleOCR داده می‌شود (ورودی numpy باید BGR باشد).
"""
import logging
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

OCR_LANG = os.getenv("PADDLE_OCR_LANG", "fa")
OCR_MAX_SIDE = int(os.getenv("PADDLE_OCR_MAX_SIDE", "1920"))
OCR_DET_SIDE = int(os.getenv("PADDLE_OCR_DET_SIDE", "1280"))
OCR_MIN_CONF = float(os.getenv("PADDLE_OCR_MIN_CONF", "0.5"))
OCR_TIMEOUT = int(os.getenv("PADDLE_OCR_TIMEOUT", "170"))
# مدل فارسی خروجی بصری می‌دهد → پیش‌فرض روشن. اگر روی مدل/نسخه‌ی شما درست بود، 0 کن.
OCR_FIX_VISUAL_ORDER = os.getenv("PADDLE_OCR_REVERSE_TEXT", "1") == "1"

_ocr = None
# همه‌ی کارهای پدل فقط در این thread اجرا می‌شوند (هم ساخت مدل، هم inference)
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="paddle-ocr")
_executor_lock = threading.Lock()


# ---------------------------------------------------------------- متن
_RTL = re.compile(r"[\u0600-\u06FF]")
_LTR_RUN = re.compile(r"[A-Za-z0-9\u06F0-\u06F9\u0660-\u0669][A-Za-z0-9\u06F0-\u06F9\u0660-\u0669.,:/\-]*")
_MIRROR = str.maketrans("()[]{}<>«»", ")(][}{><»«")


def visual_to_logical(text):
    """«لاس 1399» (ترتیب بصری) → «سال 1399» (ترتیب منطقی). متن بدون حرف فارسی/عربی دست‌نخورده می‌ماند."""
    if not _RTL.search(text):
        return text
    reversed_text = text[::-1]
    # عددها و کلمه‌های لاتین باید چپ‌به‌راست بمانند → دوباره برعکسشان می‌کنیم
    reversed_text = _LTR_RUN.sub(lambda m: m.group(0)[::-1], reversed_text)
    return reversed_text.translate(_MIRROR)


def _clean(text):
    text = (
        text.replace("ي", "ی").replace("ك", "ک")
        .replace("\u200c", " ")
        .replace("\u200f", "").replace("\u200e", "")
    )
    return re.sub(r"\s+", " ", text).strip()


# ---------------------------------------------------------------- مدل
def _create_ocr():
    from paddleocr import PaddleOCR  # import سنگین است؛ فقط هنگام نیاز

    logger.info("Loading PaddleOCR (lang=%s)...", OCR_LANG)
    return PaddleOCR(
        use_angle_cls=True,
        lang=OCR_LANG,
        show_log=False,
        enable_mkldnn=False,                 # با تغییر اندازه‌ی عکس‌ها روی CPU مشکل‌ساز است
        cpu_threads=min(4, os.cpu_count() or 1),
        det_limit_side_len=OCR_DET_SIDE,
        det_limit_type="max",
    )


def _run_ocr(img):
    """فقط داخل thread اختصاصی اجرا می‌شود."""
    global _ocr
    for attempt in (1, 2):
        try:
            if _ocr is None:
                _ocr = _create_ocr()
            return _ocr.ocr(img, cls=True)
        except Exception:
            logger.exception("PaddleOCR failed (attempt %s/2)", attempt)
            _ocr = None  # مدل از نو ساخته شود
            if attempt == 2:
                raise


def _load_image(file_obj):
    img = Image.open(file_obj)
    img = ImageOps.exif_transpose(img).convert("RGB")
    w, h = img.size
    scale = OCR_MAX_SIDE / max(w, h)
    if scale < 1:
        img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
    rgb = np.array(img)
    return np.ascontiguousarray(rgb[:, :, ::-1])  # RGB → BGR


# ---------------------------------------------------------------- گروه‌بندی عطف‌ها
def _box_info(points):
    xs = [float(p[0]) for p in points]
    ys = [float(p[1]) for p in points]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    return {"x0": x0, "x1": x1, "y0": y0, "y1": y1,
            "w": x1 - x0, "h": y1 - y0, "cx": (x0 + x1) / 2, "cy": (y0 + y1) / 2}


def _x_overlap(a, b):
    inter = min(a["x1"], b["x1"]) - max(a["x0"], b["x0"])
    narrow = min(a["w"], b["w"])
    return inter / narrow if narrow > 0 else 0


def _group_into_spines(lines):
    """خط‌های عمودی که روی هم‌افتادگی افقی دارند = یک عطف. خط‌های افقی، هرکدام مستقل."""
    vertical = [l for l in lines if l["h"] >= l["w"] * 1.2]
    horizontal = [l for l in lines if l["h"] < l["w"] * 1.2]

    groups = []
    for line in sorted(vertical, key=lambda l: l["cx"]):
        for g in groups:
            if _x_overlap(g["box"], line) >= 0.4:
                g["lines"].append(line)
                x0 = min(g["box"]["x0"], line["x0"])
                x1 = max(g["box"]["x1"], line["x1"])
                g["box"] = {"x0": x0, "x1": x1, "w": x1 - x0, "cx": (x0 + x1) / 2}
                break
        else:
            groups.append({"box": {k: line[k] for k in ("x0", "x1", "w", "cx")}, "lines": [line]})

    result = [{"cx": g["box"]["cx"], "lines": sorted(g["lines"], key=lambda l: l["cy"])} for g in groups]
    result += [{"cx": l["cx"], "lines": [l], "_y": l["cy"]} for l in horizontal]

    # قفسه‌ی فارسی: از راست به چپ. خط‌های افقی (کتاب‌های خوابیده) بعد از عطف‌ها، از بالا به پایین.
    spines = sorted([r for r in result if "_y" not in r], key=lambda r: -r["cx"])
    flat = sorted([r for r in result if "_y" in r], key=lambda r: r["_y"])
    return spines + flat


# ---------------------------------------------------------------- API اصلی
def extract_book_titles(file_obj):
    """→ [{ "title": str, "lines": [str], "confidence": float }]"""
    img = _load_image(file_obj)

    with _executor_lock:  # درخواست‌ها پشت‌سرهم اجرا شوند
        raw = _executor.submit(_run_ocr, img).result(timeout=OCR_TIMEOUT)
    detections = raw[0] if raw and raw[0] else []

    lines = []
    for points, (text, conf) in detections:
        text = _clean(text)
        if OCR_FIX_VISUAL_ORDER:
            text = visual_to_logical(text)
        # خط‌های کوتاه، فقط عدد/علامت یا کم‌اطمینان حذف می‌شوند
        if conf < OCR_MIN_CONF or len(text) < 2 or not re.search(r"[^\W\d_]", text):
            continue
        info = _box_info(points)
        info.update({"text": text, "conf": float(conf)})
        lines.append(info)

    books = []
    for group in _group_into_spines(lines):
        group_lines = group["lines"]
        # عنوان = بزرگ‌ترین خط (معمولاً عنوان درشت‌تر از نام نویسنده/ناشر است)
        main = max(group_lines, key=lambda l: l["w"] * l["h"])
        books.append({
            "title": main["text"],
            "lines": [l["text"] for l in group_lines],
            "confidence": round(sum(l["conf"] for l in group_lines) / len(group_lines), 3),
        })
    return books
