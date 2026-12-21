"""Local format and ID-number screening for scanned Kenyan national IDs."""
import re
import subprocess
import time
from threading import BoundedSemaphore

import pymupdf


_OCR_SLOT = BoundedSemaphore(1)


def _read_scan(page, area, mode, deadline):
    scale = min(5, 3200 / max(area.width, area.height))
    scan = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=area, colorspace=pymupdf.csGRAY)
    return subprocess.run(
        ["tesseract", "stdin", "stdout", "-l", "eng", "--psm", mode],
        input=scan.tobytes("png"), capture_output=True,
        timeout=max(0.1, deadline - time.monotonic()), check=True,
    ).stdout.decode("utf-8", errors="replace").upper()


def _scan_evidence(recognized, expected):
    text = re.sub(r"\s+", " ", recognized)
    header = re.search(r"REPUBLIC\s+OF\s+KENYA|JAMHURI\s+YA\s+KENYA", text)
    front = header and re.search(
        r"DATE\s+OF\s+BIRTH|ID\s+(?:NUMBER|NO)\b|\bIDENTITY\s+CARD\b|\bMAISHA\s+(?:NAMBA|NUMBER)\b",
        text,
    )
    back_fields = (
        r"DISTRICT\s+OF\s+ISSUE", r"\bDIVISION\b",
        r"\bSUB[ -]*LOCATION\b", r"\bPLACE\s+OF\s+ISSUE\b",
    )
    # Maisha cards carry the document number followed by a check digit in
    # the first machine-readable line. Compare the number field on its own.
    mrz_numbers = set()
    for line in recognized.splitlines():
        compact = re.sub(r"[ \t]", "", line)
        match = re.fullmatch(r"I[<D]KEN([0-9<]{9})[0-9][A-Z0-9<]{13,17}", compact)
        if match and "<<" in compact:
            mrz_numbers.add(match[1].rstrip("<"))
    back = bool(mrz_numbers or sum(bool(re.search(pattern, text)) for pattern in back_fields) >= 2
                or re.search(r"\bI[<D]KEN[A-Z0-9< ]{5,}<<", text))
    number = r"[ \t]*".join(expected)
    matched = bool(expected and (expected in mrz_numbers or
                   re.search(rf"(?<!\d){number}(?!\d)", recognized)))
    return bool(front), back, matched


def validate_kenyan_id_copy(pdf, national_id):
    """Screen both card faces and the registered document number on one PDF page."""
    expected = re.sub(r"\D", "", str(national_id or ""))
    try:
        with pymupdf.open(stream=pdf, filetype="pdf") as document:
            if document.needs_pass or document.page_count != 1:
                raise ValueError("Upload one unlocked PDF page showing the front and back of your Kenyan National ID.")
            page = document[0]
            images = page.get_image_info()
            if not images:
                raise ValueError("Upload a scan or photograph of both sides of your Kenyan National ID on one PDF page.")
            if page.rect.is_empty:
                raise ValueError("Upload a readable one-page PDF of your Kenyan National ID.")
            if not _OCR_SLOT.acquire(blocking=False):
                raise ValueError("ID scanning is busy. Try saving your ID copy again in a moment.")
            try:
                deadline = time.monotonic() + 12
                evidence = _scan_evidence(_read_scan(page, page.rect, "11", deadline), expected)
                if not all(evidence):
                    # Separately embedded cards often OCR better when each face
                    # is rendered on its own. Ignore tiny decorative images.
                    regions = [pymupdf.Rect(item["bbox"]) & page.rect for item in images]
                    regions = sorted((r for r in regions if r.get_area() >= page.rect.get_area() * 0.03),
                                     key=lambda r: r.get_area(), reverse=True)[:2]
                    for region in regions:
                        if region == page.rect:
                            continue
                        for mode in ("11", "6"):
                            found = _scan_evidence(_read_scan(page, region, mode, deadline), expected)
                            evidence = tuple(old or new for old, new in zip(evidence, found))
                            if all(evidence):
                                return
            finally:
                _OCR_SLOT.release()
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("ID scanning is temporarily unavailable. Try a clear scan again later.") from exc
    except (pymupdf.FileDataError, RuntimeError) as exc:
        raise ValueError("The ID PDF could not be read. Upload a clear, unlocked one-page PDF.") from exc

    front, back, matched = evidence
    if not front:
        raise ValueError("The front of the Kenyan National ID could not be read. Upload a clearer scan of both sides.")
    if not back:
        raise ValueError("The back of the ID could not be read. Put both sides on the same page and retake the scan.")
    if not matched:
        raise ValueError("We could not read your registered National ID number on the scan. Check the ID and upload a clearer copy.")
