"""Scanned-page simulation: rasterise, then add rotation, blur, noise and speckle."""

from __future__ import annotations

import re
from typing import Any

import cv2
import numpy as np
import pymupdf
from numpy.typing import NDArray

SCAN_DPI = 200
JPEG_QUALITY = 60


def scan_pdf(digital_pdf: bytes, seed: int) -> bytes:
    """Return an image-only PDF (no text layer). Deterministic for a given input and seed."""
    rng = np.random.default_rng(seed)
    src = pymupdf.open(stream=digital_pdf, filetype="pdf")
    out = pymupdf.open()
    for page_no in range(len(src)):
        page = src[page_no]
        pix = page.get_pixmap(dpi=SCAN_DPI, colorspace=pymupdf.csGRAY)
        img: NDArray[Any] = (
            np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width).copy()
        )
        h, w = img.shape

        angle = float(rng.uniform(-1.6, 1.6))
        rot = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
        img = cv2.warpAffine(img, rot, (w, h), borderValue=250)

        sigma = float(rng.uniform(0.6, 1.1))
        img = cv2.GaussianBlur(img, (0, 0), sigmaX=sigma)

        shade = np.linspace(0, float(rng.uniform(6, 16)), w, dtype=np.float32)[None, :]
        noisy = img.astype(np.float32) - shade + rng.normal(0, 4.0, img.shape).astype(np.float32)
        specks = rng.random(img.shape) < 0.0003
        noisy[specks] = rng.uniform(0, 120, int(specks.sum())).astype(np.float32)
        img = np.clip(noisy, 0, 255).astype(np.uint8)

        ok, jpg = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), JPEG_QUALITY])
        if not ok:
            raise RuntimeError("JPEG encoding failed")
        new_page = out.new_page(width=page.rect.width, height=page.rect.height)
        new_page.insert_image(new_page.rect, stream=jpg.tobytes())
    out.set_metadata(
        {"title": "", "author": "TenderLens synthetic scan", "producer": "", "creator": "",
         "creationDate": "", "modDate": ""}
    )
    result: bytes = out.tobytes(garbage=3, deflate=True, no_new_id=True)
    # PyMuPDF still writes a random trailer /ID; replace it with a fixed value of the same
    # length so byte offsets stay valid and the output is reproducible.
    return re.sub(
        rb"/ID\[<[0-9A-Fa-f]{32}><[0-9A-Fa-f]{32}>\]",
        b"/ID[<" + b"0" * 32 + b"><" + b"0" * 32 + b">]",
        result,
    )
