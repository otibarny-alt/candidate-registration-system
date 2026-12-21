"""Local format and ID-number screening for scanned Kenyan national IDs."""
import re
import subprocess
from threading import BoundedSemaphore

import pymupdf


_OCR_SLOT = BoundedSemaphore(1)


def validate_kenyan_id_copy(pdf, national_id):
    """Require both card faces and the applicant's ID number on one scanned page."""
    try:
        with pymupdf.open(stream=pdf, filetype="pdf") as document:
            if document.needs_pass or document.page_count != 1:
                raise ValueError("Upload one unlocked PDF page showing the front and back of your Kenyan National ID.")
            page = document[0]
            if not page.get_image_info():
                raise ValueError("Upload a scan or photograph of both sides of your Kenyan National ID on one PDF page.")
            longest_edge = max(page.rect.width, page.rect.height)
            if not 0 < longest_edge:
                raise ValueError("Upload a readable one-page PDF of your Kenyan National ID.")
            scale = min(300 / 72, 3200 / longest_edge)
            if not _OCR_SLOT.acquire(blocking=False):
                raise ValueError("ID scanning is busy. Try saving your ID copy again in a moment.")
            try:
                scan = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csGRAY)
                recognized = subprocess.run(
                    ["tesseract", "stdin", "stdout", "-l", "eng", "--psm", "11"],
                    input=scan.tobytes("png"), capture_output=True, timeout=12, check=True,
                ).stdout.decode("utf-8", errors="replace")
            finally:
                _OCR_SLOT.release()
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("ID scanning is temporarily unavailable. Try a clear scan again later.") from exc
    except (pymupdf.FileDataError, RuntimeError) as exc:
        raise ValueError("The ID PDF could not be read. Upload a clear, unlocked one-page PDF.") from exc

    text = re.sub(r"\s+", " ", recognized.upper())
    header = re.search(r"REPUBLIC\s+OF\s+KENYA|JAMHURI\s+YA\s+KENYA", text)
    front = re.search(r"DATE\s+OF\s+BIRTH|ID\s+(?:NUMBER|NO)\b|NATIONAL\s+IDENTITY\s+CARD", text)
    if not header or not front:
        raise ValueError("The front of the Kenyan National ID could not be read. Upload a clearer scan of both sides.")
    back_fields = [
        r"DISTRICT\s+OF\s+ISSUE", r"\bDIVISION\b", r"\bSUB[ -]*LOCATION\b",
        r"\bPLACE\s+OF\s+ISSUE\b",
    ]
    reverse = sum(bool(re.search(field, text)) for field in back_fields) >= 2
    machine_readable = re.search(r"\bI[<D]KEN[A-Z0-9< ]{5,}<<", text)
    if not reverse and not machine_readable:
        raise ValueError("The back of the ID could not be read. Put both sides on the same page and retake the scan.")
    expected = re.sub(r"\D", "", str(national_id or ""))
    number = r"[ \t]*".join(expected)
    if not expected or not re.search(rf"(?<!\d){number}(?!\d)", recognized):
        raise ValueError("We could not read your registered National ID number on the scan. Check the ID and upload a clearer copy.")
