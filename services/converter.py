"""PDF conversion via DeckCraft.

DeckCraft is a headless Rust CLI that opens .pptx and exports PDF directly —
no office-suite boot per conversion, which is what made renders crawl (and
hit the 120 s ceiling) on the 1-vCPU demo box. It is the only engine: there
is no LibreOffice fallback (the packages were removed from the image to save
disk and RAM).

Engine binary: settings.deckcraft_path, else `deckcraft-cli` on PATH.

Contract (unchanged from the LibreOffice era): returns the produced PDF
path, deletes the source .pptx only on success, and raises RuntimeError
(which the worker retries) on timeout or failure.
"""

import asyncio
import shutil
from pathlib import Path

from core.config import settings

# Hard ceiling for one conversion; a hung renderer must never wedge the
# worker (the message would stay unacked and hang again on redelivery).
CONVERT_TIMEOUT_SECONDS = 120


def deckcraft_binary() -> str | None:
    """DeckCraft CLI: explicit path from settings, else PATH lookup."""
    if settings.deckcraft_path:
        return settings.deckcraft_path
    return shutil.which("deckcraft-cli") or shutil.which("deckcraft")


async def convert_to_pdf(source_path: str, output_dir: str) -> str:
    """Convert .pptx to PDF via `deckcraft-cli run --in FILE --export OUT`."""
    src = Path(source_path).resolve()
    outdir = Path(output_dir).resolve()
    outdir.mkdir(parents=True, exist_ok=True)

    binary = deckcraft_binary()
    if not binary:
        raise RuntimeError(
            "DeckCraft executable not found (deckcraft-cli). "
            "Install it or set DECKCRAFT_PATH."
        )
    pdf_path = outdir / f"{src.stem}.pdf"
    pdf_path.unlink(missing_ok=True)  # stale output must not fake success

    proc = await asyncio.create_subprocess_exec(
        binary,
        "run",
        "--in",
        str(src),
        "--export",
        str(pdf_path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=CONVERT_TIMEOUT_SECONDS
        )
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError(
            f"DeckCraft conversion timed out after {CONVERT_TIMEOUT_SECONDS}s"
        ) from None

    if proc.returncode != 0 or not pdf_path.exists():
        raise RuntimeError(
            f"DeckCraft conversion failed (exit {proc.returncode}): "
            f"{stderr.decode(errors='replace') or stdout.decode(errors='replace')}"
        )

    src.unlink(missing_ok=True)
    return str(pdf_path)