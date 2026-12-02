"""PPTX -> PDF (LibreOffice) -> PNG (pdftoppm)."""
from __future__ import annotations

import logging
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Callable

from PIL import Image

from config import Config
from fonts import ensure_fontconfig, font_env

log = logging.getLogger(__name__)


class RenderError(Exception):
    pass


class Renderer:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        cfg.temp_dir.mkdir(parents=True, exist_ok=True)
        self.fontconfig = ensure_fontconfig(cfg.fonts_dir, cfg.temp_dir)

    # ------------------------------------------------------------------ tools
    def check_tools(self) -> list[str]:
        problems = []
        if shutil.which(shlex.split(self.cfg.soffice_bin)[0]) is None:
            problems.append("LibreOffice (soffice) not found. Install: sudo apt install libreoffice")
        if shutil.which(self.cfg.pdftoppm_bin) is None:
            problems.append("pdftoppm not found. Install: sudo apt install poppler-utils")
        return problems

    # ---------------------------------------------------------------- PPTX->PDF
    def _convert_chunk(self, pptx_files: list[Path], pdf_dir: Path) -> None:
        # A throw-away LibreOffice profile avoids lock clashes with a running
        # desktop LibreOffice and keeps every run isolated.
        with tempfile.TemporaryDirectory(prefix="lo_profile_", dir=self.cfg.temp_dir) as profile:
            cmd = [
                *shlex.split(self.cfg.soffice_bin),
                f"-env:UserInstallation={Path(profile).resolve().as_uri()}",
                "--headless", "--norestore", "--nologo", "--nodefault",
                "--convert-to", "pdf", "--outdir", str(pdf_dir),
                *[str(p) for p in pptx_files],
            ]
            try:
                proc = subprocess.run(
                    cmd, env=font_env(self.fontconfig), capture_output=True, text=True,
                    timeout=self.cfg.convert_timeout,
                )
            except subprocess.TimeoutExpired as exc:
                raise RenderError("LibreOffice timed out during conversion.") from exc
            except OSError as exc:
                raise RenderError(f"LibreOffice could not be started: {exc.strerror}") from exc
            if proc.returncode != 0:
                log.error("soffice failed: %s", proc.stderr[-500:])

    def pptx_to_pdfs(
        self, pptx_files: list[Path], pdf_dir: Path, cancelled: Callable[[], bool] | None = None
    ) -> dict[Path, Path | None]:
        """Convert many PPTX files (one LibreOffice start per chunk). Missing PDFs map to None."""
        pdf_dir.mkdir(parents=True, exist_ok=True)
        result: dict[Path, Path | None] = {}
        size = max(1, self.cfg.convert_chunk_size)
        for i in range(0, len(pptx_files), size):
            if cancelled and cancelled():
                break
            chunk = pptx_files[i:i + size]
            try:
                self._convert_chunk(chunk, pdf_dir)
            except RenderError:
                log.exception("chunk conversion failed")
            for f in chunk:
                pdf = pdf_dir / f"{f.stem}.pdf"
                result[f] = pdf if pdf.exists() else None
            # Retry any failures one by one (a single bad file must not sink the chunk).
            for f in chunk:
                if result[f] is None and not (cancelled and cancelled()):
                    try:
                        self._convert_chunk([f], pdf_dir)
                    except RenderError:
                        continue
                    pdf = pdf_dir / f"{f.stem}.pdf"
                    result[f] = pdf if pdf.exists() else None
        return result

    # ---------------------------------------------------------------- PDF->PNG
    def pdf_to_png(self, pdf: Path, png: Path) -> Path:
        stem = png.with_suffix("")
        cmd = [self.cfg.pdftoppm_bin, "-png", "-r", str(self.cfg.png_dpi), "-f", "1", "-l", "1",
               "-singlefile", str(pdf), str(stem)]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise RenderError("PDF to PNG conversion failed.") from exc
        out = stem.with_suffix(".png")
        if proc.returncode != 0 or not out.exists():
            raise RenderError("PDF to PNG conversion failed.")
        try:
            with Image.open(out) as im:
                im.verify()
        except Exception as exc:
            raise RenderError("Generated PNG is not a valid image.") from exc
        return out
