"""Certificate engine shared by individual (/set_name) and batch (/create_zip) modes."""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from config import Config
from database import TemplateRecord
from image_renderer import Renderer, RenderError
from pptx_processor import FitError, PlaceholderError, TemplateError, check_template, fill_certificate
from validators import unique_filename

log = logging.getLogger(__name__)


class GenerationCancelled(Exception):
    pass


@dataclass
class CertResult:
    name: str
    filename: str
    path: Path | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.path is not None and self.error is None


def cfg_for_template(cfg: Config, template: TemplateRecord | None) -> Config:
    """Config copy pointing at a user's template (None = built-in default)."""
    if template is None:
        return cfg
    return replace(
        cfg,
        template_path=cfg.uploads_dir / template.filename,
        name_placeholder=template.name_ph,
        description_placeholder=template.desc_ph,
        name_underline_shape="",
    )


class CertificateGenerator:
    def __init__(self, cfg: Config, renderer: Renderer | None = None):
        self.cfg = cfg
        self.renderer = renderer or Renderer(cfg)

    def preflight(self, template: TemplateRecord | None = None) -> None:
        """Raise if tools/template/placeholders are not usable (generation must not start)."""
        problems = self.renderer.check_tools()
        if problems:
            raise RenderError(" ".join(problems))
        cfg = cfg_for_template(self.cfg, template)
        check_template(cfg.template_path, cfg)  # TemplateError / PlaceholderError

    def generate(
        self,
        names: list[str],
        description: str,
        work_dir: Path,
        progress: Callable[[int, int], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
        template: TemplateRecord | None = None,
    ) -> list[CertResult]:
        """Return one CertResult per name (same order). PNGs are written to work_dir/png."""
        cfg = cfg_for_template(self.cfg, template)
        self.preflight(template)
        work_dir = Path(work_dir)
        pptx_dir, pdf_dir, png_dir = work_dir / "pptx", work_dir / "pdf", work_dir / "png"
        for d in (pptx_dir, pdf_dir, png_dir):
            d.mkdir(parents=True, exist_ok=True)

        total = len(names)
        used: set[str] = set()
        results: list[CertResult] = []
        pending: list[tuple[int, Path]] = []

        def check_cancel():
            if cancelled and cancelled():
                raise GenerationCancelled()

        # Stage 1: one fresh PPTX per participant.
        for i, name in enumerate(names):
            check_cancel()
            fname = unique_filename(name, used)
            result = CertResult(name=name, filename=fname)
            results.append(result)
            pptx = pptx_dir / f"cert_{i:04d}.pptx"
            try:
                fill_certificate(cfg.template_path, pptx, name, description, cfg, self.renderer.fontconfig)
                pending.append((i, pptx))
            except PlaceholderError:
                raise  # template problem: stop the whole run
            except TemplateError:
                raise
            except FitError as exc:
                result.error = str(exc)
            except Exception:
                log.exception("PPTX generation failed for index %s", i)
                result.error = "Could not build the certificate file."
        # Stage 2: PPTX -> PDF
        check_cancel()
        pdfs = self.renderer.pptx_to_pdfs([p for _, p in pending], pdf_dir, cancelled) if pending else {}
        check_cancel()
        # Stage 3: PDF -> PNG
        done = total - len(pending)
        for i, pptx in pending:
            check_cancel()
            result = results[i]
            pdf = pdfs.get(pptx)
            if pdf is None:
                result.error = "PDF conversion failed."
            else:
                try:
                    tmp_png = self.renderer.pdf_to_png(pdf, png_dir / f"cert_{i:04d}.png")
                    final = png_dir / result.filename
                    os.replace(tmp_png, final)
                    result.path = final
                except RenderError as exc:
                    result.error = str(exc)
            done += 1
            if progress:
                progress(done, total)
        if progress:
            progress(total, total)
        return results
