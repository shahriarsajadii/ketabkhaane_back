import logging

from django.conf import settings
from rest_framework import serializers
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.views import APIView

from core.permissions import MethodPermission
from core.responses import ResponseHelper

from .consts import BookOcrPermissions

logger = logging.getLogger(__name__)
book_rh = ResponseHelper("کتاب", "کتاب‌ها")


class ShelfImageSerializer(serializers.Serializer):
    # سقف حجم جدا از عکس جلد است؛ عکس قفسه با موبایل بزرگ‌تر است (پیش‌فرض ۱۰ مگابایت)
    image = serializers.ImageField(error_messages={
        "required": "فایل عکس ارسال نشده است.",
        "invalid_image": "فایل ارسال‌شده یک عکس معتبر نیست.",
        "empty": "فایل خالی است.",
    })

    def validate_image(self, value):
        limit = getattr(settings, "BOOK_OCR_MAX_MB", 10)
        if value.size > limit * 1024 * 1024:
            raise serializers.ValidationError(f"حجم عکس نباید بیشتر از {limit} مگابایت باشد.")
        return value


def _debug_errors(exc):
    """فقط در حالت DEBUG علت واقعی خطا به فرانت می‌رود تا راحت پیدا شود."""
    if settings.DEBUG:
        return {"detail": [f"{type(exc).__name__}: {exc}"]}
    return None


class ShelfOcr(APIView):
    """
    POST /api/books/ocr_shelf/   (multipart: image=<file>)
    → [{ title, lines, confidence }]  ؛ از راست به چپ مرتب شده
    """
    permission_classes = [MethodPermission]
    permission_by_method = BookOcrPermissions
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        serializer = ShelfImageSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        image = serializer.validated_data["image"]

        try:
            from .ocr_service import extract_book_titles
            books = extract_book_titles(image)

        except ImportError as exc:
            logger.exception("OCR import error: %s", exc)
            return book_rh.failed_response(
                message=f"OCR dependency error: {exc}",
                status_code=500,
            )

        except Exception as exc:
            logger.exception("OCR processing error: %s", exc)
            return book_rh.failed_response(
                message="خواندن متن عکس ناموفق بود.",
                errors=_debug_errors(exc),
                status_code=500,
            )

        if not books:
            return book_rh.not_found_response(message="متنی در عکس پیدا نشد.")

        return book_rh.success_get_all_response(data=books)
