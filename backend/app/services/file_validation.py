import os
import re
from typing import Set, Tuple
from fastapi import HTTPException, UploadFile

ALLOWED_EXTENSIONS: Set[str] = {
    "pdf",
    "docx",
    "xlsx",
    "xls",
    "csv",
    "pptx",
    "txt",
    "md",
    "json",
    "html",
    "htm",
    "png",
    "jpg",
    "jpeg",
    "webp",
    "bmp",
    "tiff",
}

TEXT_EXTENSIONS: Set[str] = {"txt", "md", "csv", "json", "html", "htm"}
ZIP_EXTENSIONS: Set[str] = {"docx", "xlsx", "pptx"}


def sanitize_filename(filename: str, max_length: int = 120) -> str:
    """Strip path separators/control chars and bound filename length."""
    base = os.path.basename((filename or "document").replace("\\", "/"))
    base = re.sub(r"[\x00-\x1f<>:\"/\\|?*]+", "_", base).strip(". ")
    if not base:
        base = "document"
    if len(base) > max_length:
        stem, ext = os.path.splitext(base)
        keep = max(1, max_length - len(ext))
        base = f"{stem[:keep]}{ext}"
    return base


def extract_and_validate_extension(filename: str) -> str:
    if not filename or "." not in filename:
        raise HTTPException(status_code=400, detail="File must have a valid extension.")
    ext = filename.rsplit(".", 1)[-1].lower().strip()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type '.{ext}'. Allowed: {', '.join(sorted(ALLOWED_EXTENSIONS))}",
        )
    return ext


def validate_magic_bytes(file_path: str, ext: str) -> None:
    """Verify file header matches declared extension."""
    with open(file_path, "rb") as f:
        header = f.read(4096)

    if not header:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    if ext == "pdf":
        if not header.lstrip().startswith(b"%PDF"):
            raise HTTPException(status_code=400, detail="Invalid PDF file header.")
        return

    if ext in ZIP_EXTENSIONS:
        if not header.startswith(b"PK"):
            raise HTTPException(status_code=400, detail=f"Invalid .{ext} file header (expected ZIP container).")
        return

    if ext == "xls":
        if not (header.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1") or header.startswith(b"PK")):
            raise HTTPException(status_code=400, detail="Invalid .xls file header.")
        return

    if ext == "png":
        if not header.startswith(b"\x89PNG\r\n\x1a\n"):
            raise HTTPException(status_code=400, detail="Invalid PNG image header.")
        return

    if ext in ("jpg", "jpeg"):
        if not header.startswith(b"\xff\xd8\xff"):
            raise HTTPException(status_code=400, detail="Invalid JPEG image header.")
        return

    if ext == "webp":
        if not (header.startswith(b"RIFF") and header[8:12] == b"WEBP"):
            raise HTTPException(status_code=400, detail="Invalid WEBP image header.")
        return

    if ext == "bmp":
        if not header.startswith(b"BM"):
            raise HTTPException(status_code=400, detail="Invalid BMP image header.")
        return

    if ext == "tiff":
        if not (header.startswith(b"II*\x00") or header.startswith(b"MM\x00*")):
            raise HTTPException(status_code=400, detail="Invalid TIFF image header.")
        return

    if ext in TEXT_EXTENSIONS:
        if b"\x00" in header:
            raise HTTPException(status_code=400, detail=f"Binary content detected in .{ext} text file.")
        try:
            header.decode("utf-8")
        except UnicodeDecodeError:
            try:
                header.decode("latin-1")
            except UnicodeDecodeError:
                raise HTTPException(status_code=400, detail=f"Unable to decode .{ext} file as text.")


async def stream_upload_to_temp(
    upload_file: UploadFile,
    dest_path: str,
    max_bytes: int,
    chunk_size: int = 1024 * 1024,
) -> int:
    """Stream UploadFile to dest_path in chunks, aborting with 413 if over max_bytes."""
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    total_bytes = 0
    try:
        with open(dest_path, "wb") as out:
            while True:
                chunk = await upload_file.read(chunk_size)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"File exceeds maximum allowed size of {max_bytes // (1024 * 1024)} MB.",
                    )
                out.write(chunk)
        return total_bytes
    except Exception:
        if os.path.exists(dest_path):
            try:
                os.remove(dest_path)
            except OSError:
                pass
        raise
