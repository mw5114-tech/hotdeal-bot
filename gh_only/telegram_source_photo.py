"""Download only a photo attached to the exact public Jirum Telegram message.

A source-attached photo is not an independently verified Coupang option image.
Untrusted third-party link-preview images are excluded.
"""
from __future__ import annotations

from pathlib import Path
from urllib import request
from urllib.parse import urlsplit

MAX_PHOTO_BYTES = 2_500_000


def allowed_source_photo(url: str | None) -> bool:
    if not isinstance(url, str) or not 20 < len(url) <= 2500:
        return False
    try:
        p = urlsplit(url)
        host = (p.hostname or "").lower()
        return (p.scheme == "https"
                and (host == "telesco.pe" or host.endswith(".telesco.pe")
                     or host == "telegram-cdn.org" or host.endswith(".telegram-cdn.org"))
                and p.port in (None, 443) and p.username is None and p.password is None
                and not p.fragment and p.path.startswith("/file/"))
    except ValueError:
        return False


def download_source_photo(url: str | None, output: Path, source_message_id: int,
                          opener=None) -> dict:
    if not allowed_source_photo(url):
        return {"status": "TELEGRAM_PHOTO_URL_UNTRUSTED", "saved_name": None}
    req = request.Request(url, headers={
        "Accept": "image/*", "User-Agent": "Mozilla/5.0",
    })
    try:
        op = opener or request.urlopen
        with op(req, timeout=20) as resp:
            if resp.status != 200 or resp.geturl() != url:
                return {"status": "TELEGRAM_PHOTO_REDIRECT_OR_STATUS",
                        "saved_name": None}
            mime = resp.headers.get_content_type()
            data = resp.read(MAX_PHOTO_BYTES + 1)
    except Exception as exc:
        return {"status": "TELEGRAM_PHOTO_DOWNLOAD_FAILED",
                "error_type": type(exc).__name__, "saved_name": None}
    ext = {"image/jpeg": ".jpg", "image/png": ".png",
           "image/webp": ".webp"}.get(mime)
    valid = ((ext == ".jpg" and data.startswith(bytes((255, 216, 255))))
             or (ext == ".png" and data.startswith(bytes((137, 80, 78, 71, 13, 10, 26, 10))))
             or (ext == ".webp" and data.startswith(b"RIFF")
                 and data[8:12] == b"WEBP"))
    if not valid or not 1000 <= len(data) <= MAX_PHOTO_BYTES:
        return {"status": "TELEGRAM_PHOTO_CONTENT_INVALID", "saved_name": None}
    filename = f"jirum_{source_message_id}_telegram_source_photo{ext}"
    (output / filename).write_bytes(data)
    return {"status": "IMAGE_SAVED", "saved_name": filename,
            "image_source": "telegram_attached_photo", "bytes": len(data)}


def fetch_404_source_photo(deal: dict, output: Path) -> dict:
    """Re-read exact public source; bind attachment to original link and price."""
    from gh_only.jirum_manual_queue import fetch_exact_source_post
    from gh_only.daangn_draft import normalized_title
    import re
    mid = deal.get("source_message_id")
    if type(mid) is not int or deal.get("source_post_url") != f"https://t.me/jirum/{mid}":
        return {"status": "TELEGRAM_SOURCE_MISMATCH"}
    try:
        source = fetch_exact_source_post(mid) or {}
        if (source.get("source_message_id") != mid
                or source.get("source_post_url") != deal["source_post_url"]
                or source.get("original_purchase_url") != deal.get("original_purchase_url")
                or source.get("sale_price_krw") != deal.get("sale_price_krw")
                or source.get("image_provenance") != "telegram_attached_photo"):
            return {"status": "TELEGRAM_SOURCE_MISMATCH"}
        title = normalized_title(source.get("source_text", "")) or source.get("title", "")
        title = re.sub(r"^\s*\[(?:쿠팡|핫딜)\]\s*", "", title)
        title = re.sub(r"\s*\([^()]*[\d,]+\s*원[^()]*\)\s*$", "", title).strip()
        if not 2 <= len(title) <= 150 or re.search(r"\d+\s*%|[\d,]+\s*원|https?://",title):
            return {"status": "TELEGRAM_SOURCE_TITLE_UNSAFE"}
        photo = download_source_photo(source.get("image_url_candidate"), output, mid)
        return {**photo, "source_title": title}
    except Exception as exc:
        return {"status": "TELEGRAM_SOURCE_PHOTO_ERROR", "error_type": type(exc).__name__}


def eligible_404_draft(row: dict) -> bool:
    """Strict sale-only exception, never general permission for source photos."""
    import re
    mid = row.get("source_message_id")
    photo = row.get("photo") or {}
    caption = row.get("caption") or {}
    name = caption.get("product_name")
    return bool(
        row.get("telegram_404_sale_only") is True
        and type(mid) is int and row.get("source_post_url") == f"https://t.me/jirum/{mid}"
        and row.get("image_http_status") == 404
        and row.get("image_metadata_status") == "LOWCHART_ITEM_PAGE_NOT_FOUND"
        and (row.get("history") or {}).get("http_status") == 404
        and (row.get("product_identity") or {}).get("status") == "EXACT_ITEM_IDENTIFIED"
        and row.get("source_photo_verified") is True
        and row.get("image_source") == photo.get("image_source") == "telegram_attached_photo"
        and photo.get("status") == "IMAGE_SAVED"
        and isinstance(photo.get("saved_name"), str)
        and re.fullmatch(rf"jirum_{mid}_telegram_source_photo\.(?:jpg|png|webp)", photo["saved_name"])
        and row.get("product_name_source") == "telegram_product_title"
        and isinstance(name, str) and 2 <= len(name) <= 150
        and not re.search(r"\d+\s*%|[\d,]+\s*원|https?://", name)
        and type(caption.get("sale_price_krw")) is int and caption["sale_price_krw"] > 0
        and all(caption.get(k) is None for k in (
            "comparison_reference_price_krw", "comparison_reference_source",
            "approx_discount_vs_reference_pct", "observed_average_krw",
            "fallcent_observed_average_krw", "actual_discount_vs_reference_pct"))
        and caption.get("reference_discount_under_one_pct") is False
        and row.get("price_reference_verified") is False
        and row.get("observed_low_verified_for_deal") is False
        and caption.get("caption", "").split("\n\n")[:2] == [
            "[핫딜] " + name, f"🔥 핫딜 특가 : {caption['sale_price_krw']:,}원"]
    )
