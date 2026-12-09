"""Resume tailoring endpoints: upload CV -> pick a template -> tailor with
AI -> download resume (PDF or DOCX).

Maps onto this pipeline (see app/utils/timing.py for the exact report
format each step is timed against):

  1. CV Parsing        - /upload  (one-time per CV: parse, structure, cache)
  2. JD Analysis        - /tailor (no AI)
  3. Resume Matching     - /tailor (no AI)
  4. Prompt Build        - /tailor (inside ai_tailor.tailor_resume)
  5. OpenAI              - /tailor (inside ai_tailor.tailor_resume - ONE call)
  6. Validation          - /tailor (ATS re-scoring + resume_validator checks)
  7. PDF Generation      - /download (Jinja2 template + Playwright render)
  8. DOCX Generation     - /download (only when format=docx: Word COM
                            converts the just-rendered PDF, see
                            app/services/docx_to_pdf.convert_to_docx)
  9. Response            - /download (zip named Name_stack_company)

Since steps 2-9 span three separate HTTP requests (upload/tailor/download),
each step's duration is persisted per file_id (see file_utils.save_perf_stages)
and carried forward, so /tailor's and /download's printed reports are
cumulative - /download's report covers the whole pipeline end to end.

The master CV is a content source only (see app/services/cv_structurer.py) -
its own visual layout is never preserved. Instead, the tailored content is
rendered into a separately-selected HTML/CSS template (see
app/services/template_renderer.py and app/services/template_registry.py).
"""
import asyncio
import logging
import shutil
from pathlib import Path

from docx import Document as DocxDocument
from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse, Response

from app.api.deps import get_approved_user
from app.core.config import settings
from app.models.schemas import (
    JobLinkHistoryItem,
    ResumeMetadata,
    ResumeTemplateInfo,
    TailorRequest,
    TailorResponse,
    UploadResponse,
    UserPublic,
)
from app.services.ai_application_answers import generate_application_answers, normalize_application_questions
from app.services.ai_cover_letter import generate_cover_letter
from app.services.ai_tailor import AiTailoringError, tailor_resume
from app.services.ats_scorer import compute_ats_match
from app.services.cv_parser import CvParsingError, extract_text_from_cv
from app.services.cv_structurer import structure_cv
from app.services.docx_to_pdf import convert_to_docx
from app.services.filename_generator import generate_resume_cv_stem, generate_resume_filename, generate_resume_folder_name
from app.services.jd_analyzer import analyze_job_description
from app.services.jeff_daily_pad import ensure_jeff_daily_application_pad
from app.services.resume_matcher import match_resume_to_jd
from app.services.resume_records import (
    get_latest_resume_record,
    get_resume_record,
    list_resume_records,
    list_unique_job_links,
    save_downloaded_cv,
    save_resume_record,
)
from app.services.resume_validator import close_ats_gaps, validate_and_fix_resume
from app.services.template_registry import (
    create_uploaded_template,
    delete_user_template,
    get_template_by_id,
    get_template_for_user,
    list_templates_for_user,
    set_default_template,
    template_has_jinja_layout,
    ensure_uploaded_jinja_layout,
    resolve_render_layout_slug,
)
from app.services.template_renderer import render_pdf, render_pdf_from_file
from app.services.uploaded_template_render import render_uploaded_template_pdf
from app.utils import file_utils
from app.utils.timing import PerfReport

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/resume", tags=["resume"])


def _normalize_job_link(raw: str) -> str:
    link = raw.strip()
    if not link:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Job link cannot be empty.")
    if not (link.startswith("http://") or link.startswith("https://")):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Job link must start with http:// or https://",
        )
    if len(link) > 2000:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Job link is too long.")
    return link


def _require_file_owner(file_id: str, user: UserPublic) -> None:
    owner_id = file_utils.get_file_owner_id(file_id)
    if owner_id is None or owner_id != user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You do not have access to this file.")


def _template_info(template) -> ResumeTemplateInfo:
    return ResumeTemplateInfo(
        slug=template.slug,
        name=template.name,
        description=template.description,
        thumbnail_url=f"/static/{template.thumbnail_path}",
        is_builtin=bool(getattr(template, "is_builtin", False)),
        is_default=bool(getattr(template, "is_default", False)),
    )


@router.get("/templates", response_model=list[ResumeTemplateInfo])
async def resume_templates(user: UserPublic = Depends(get_approved_user)) -> list[ResumeTemplateInfo]:
    """List resume templates owned by the signed-in user only."""
    return [_template_info(t) for t in list_templates_for_user(user.id)]


@router.post("/templates", response_model=ResumeTemplateInfo)
async def upload_resume_template(
    file: UploadFile = File(...),
    user: UserPublic = Depends(get_approved_user),
) -> ResumeTemplateInfo:
    """Upload a sample CV (PDF or DOCX) as a private template for this user."""
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in {".pdf", ".docx"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Template upload must be a PDF or DOCX file.",
        )
    content = await file.read()
    max_bytes = settings.max_upload_size_mb * 1024 * 1024
    if len(content) > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"File too large. Maximum size is {settings.max_upload_size_mb} MB.",
        )
    try:
        template = await create_uploaded_template(
            user_id=user.id,
            original_filename=file.filename or f"template{suffix}",
            content=content,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return _template_info(template)


@router.post("/templates/{slug}/default", response_model=ResumeTemplateInfo)
async def mark_default_template(
    slug: str,
    user: UserPublic = Depends(get_approved_user),
) -> ResumeTemplateInfo:
    try:
        template = set_default_template(user_id=user.id, slug=slug)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return _template_info(template)


@router.delete("/templates/{slug}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_resume_template(
    slug: str,
    user: UserPublic = Depends(get_approved_user),
) -> None:
    try:
        delete_user_template(user_id=user.id, slug=slug)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/upload", response_model=UploadResponse)
async def upload_cv(
    file: UploadFile = File(...),
    user: UserPublic = Depends(get_approved_user),
) -> UploadResponse:
    """Step 1 (one-time per CV): parse the document, extract text, convert
    to structured JSON (no AI - see cv_structurer.py), and cache everything
    under a generated file id so /tailor never has to re-parse or re-send
    the raw CV.

    The master CV is a content source only - its layout is never preserved
    or edited; see the module docstring."""
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in file_utils.ALLOWED_CV_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported file type. Please upload a PDF, DOC, or DOCX master CV.",
        )

    content = await file.read()
    max_bytes = settings.max_upload_size_mb * 1024 * 1024
    if len(content) > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"File is too large. Max size is {settings.max_upload_size_mb}MB.",
        )
    if not content:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Uploaded file is empty.")

    perf = PerfReport(label=f"upload:{file.filename}")

    file_id = file_utils.generate_temp_file_id()
    original_path = file_utils.save_upload(file_id, file.filename or f"cv{suffix}", content)

    shared_document = None
    if suffix == ".docx":
        try:
            shared_document = await asyncio.to_thread(DocxDocument, str(original_path))
        except Exception:  # noqa: BLE001 - structuring falls back to raw text below
            shared_document = None

    with perf.stage("CV Parsing"):
        try:
            cv_text = await asyncio.to_thread(extract_text_from_cv, original_path, shared_document)
        except CvParsingError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        master_cv = await asyncio.to_thread(structure_cv, original_path, cv_text, shared_document)

    file_utils.save_cv_text(file_id, cv_text)
    file_utils.save_master_cv(file_id, master_cv)
    file_utils.save_file_owner(file_id, user.id)
    file_utils.save_perf_stages(file_id, perf.snapshot())

    perf.log()

    return UploadResponse(
        file_id=file_id,
        file_name=file.filename or original_path.name,
        cv_text_preview=cv_text[:400],
    )


@router.post("/tailor", response_model=TailorResponse)
async def tailor(
    payload: TailorRequest,
    user: UserPublic = Depends(get_approved_user),
) -> TailorResponse:
    """Steps 2-6: analyze the JD (no AI), match it against the cached
    structured CV (no AI), build the prompt, make the single OpenAI
    request, then validate/auto-fix the result (no AI)."""
    if not payload.job_description.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Job description cannot be empty.")
    if not payload.main_stack.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Main technology stack cannot be empty.")
    if not payload.company_name.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Target company name cannot be empty.")
    job_link = _normalize_job_link(payload.job_link)
    if not payload.template_slug.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Please select a resume template.")

    template = get_template_for_user(payload.template_slug, user.id)
    if template is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown resume template '{payload.template_slug}'. Upload or pick one of your templates.",
        )

    _require_file_owner(payload.file_id, user)

    master_cv = file_utils.load_master_cv(payload.file_id)
    if master_cv is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="CV not found for this file_id. Please upload your CV again.",
        )

    perf = PerfReport(label=f"tailor:{payload.file_id} mode={settings.tailoring_mode}")
    perf.seed(file_utils.load_perf_stages(payload.file_id))

    mode = settings.tailoring_mode

    with perf.stage("JD Analysis"):
        jd_analysis = analyze_job_description(payload.job_description)

    with perf.stage("Resume Matching"):
        resume_match = match_resume_to_jd(master_cv, jd_analysis, mode=mode)

    try:
        tailored, ats_match = await tailor_resume(
            master_cv,
            jd_analysis,
            resume_match,
            payload.job_description,
            None,
            perf=perf,
            mode=mode,
            main_stack=payload.main_stack.strip(),
        )
    except AiTailoringError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    with perf.stage("Validation"):
        validation = validate_and_fix_resume(
            tailored, master_cv, None, main_stack=payload.main_stack.strip()
        )

        # Deterministic ATS / preferred-skill coverage (no second OpenAI call):
        # Skills + Summary pick up every CV-supported matched/transferable
        # term, with preferred/nice-to-haves prioritized, then re-score.
        gap_fixes = close_ats_gaps(tailored, resume_match, master_cv)
        if gap_fixes:
            validation.issues.extend(gap_fixes)
        ats_match = compute_ats_match(tailored, payload.job_description, jd_analysis)

    if not validation.is_clean:
        logger.warning("Resume validation auto-corrected issues for %s: %s", payload.file_id, validation.issues)

    file_utils.save_tailored_resume(payload.file_id, tailored)

    cover_letter = None
    if payload.include_cover_letter:
        try:
            cover_letter = await generate_cover_letter(
                tailored,
                jd_analysis,
                payload.job_description,
                payload.company_name,
                perf=perf,
            )
            file_utils.save_cover_letter(payload.file_id, cover_letter)
        except Exception as exc:  # noqa: BLE001 - letter is optional; never drop the resume
            logger.warning("Cover letter generation failed for %s: %s", payload.file_id, exc)

    application_answers = []
    questions = normalize_application_questions(payload.application_questions)
    if questions:
        try:
            application_answers = await generate_application_answers(
                tailored,
                jd_analysis,
                payload.job_description,
                payload.company_name,
                questions,
                perf=perf,
            )
            file_utils.save_application_answers(payload.file_id, application_answers)
        except Exception as exc:  # noqa: BLE001 - answers are optional; never drop the resume
            logger.warning("Application answers generation failed for %s: %s", payload.file_id, exc)

    file_utils.save_perf_stages(payload.file_id, perf.snapshot())

    # Deterministic (no AI) filename generation - see
    # app/services/filename_generator.py. The stored base name (no
    # extension) is reused by /download for both the PDF and DOCX export,
    # and also recorded as this file_id's latest ResumeRecord.
    generated_filename = generate_resume_filename(tailored.contact.name, payload.main_stack, payload.company_name)
    save_resume_record(
        file_id=payload.file_id,
        template_id=template.id,
        candidate_name=tailored.contact.name,
        main_stack=payload.main_stack.strip(),
        company_name=payload.company_name.strip(),
        generated_filename=generated_filename,
        user_id=user.id,
        job_link=job_link,
    )
    ensure_jeff_daily_application_pad(user_id=user.id, email=user.email)

    perf.log()

    return TailorResponse(
        file_id=payload.file_id,
        resume=tailored,
        ats_match=ats_match,
        generated_filename=generated_filename,
        template_slug=template.slug,
        cover_letter=cover_letter,
        application_answers=application_answers,
    )


@router.get("/history", response_model=list[ResumeMetadata])
async def resume_history(user: UserPublic = Depends(get_approved_user)) -> list[ResumeMetadata]:
    """Resume-generation history (see app/db/models.py's ResumeRecord),
    most recent first."""
    ensure_jeff_daily_application_pad(user_id=user.id, email=user.email)
    records = list_resume_records(user_id=user.id)
    slug_by_template_id = {t.id: t.slug for t in list_templates_for_user(user.id)}
    # Also resolve inactive / deleted-but-still-referenced templates by id.
    for record in records:
        if record.template_id and record.template_id not in slug_by_template_id:
            template = get_template_by_id(record.template_id)
            if template is not None:
                slug_by_template_id[template.id] = template.slug
    return [
        ResumeMetadata(
            id=record.id,
            candidate_name=record.candidate_name,
            main_stack=record.main_stack,
            company_name=record.company_name,
            job_link=getattr(record, "job_link", "") or "",
            generated_filename=record.generated_filename,
            template_slug=slug_by_template_id.get(record.template_id, "unknown"),
            created_at=record.created_at.isoformat(),
            cv_saved=bool(getattr(record, "cv_saved", False)),
        )
        for record in records
    ]


@router.get("/job-links", response_model=list[JobLinkHistoryItem])
async def job_link_history(user: UserPublic = Depends(get_approved_user)) -> list[JobLinkHistoryItem]:
    """Unique job links from the signed-in user's applications (newest first)."""
    return [JobLinkHistoryItem(**item) for item in list_unique_job_links(user.id)]


async def _render_and_cache_pdf(file_id: str, perf: PerfReport):
    """Shared by /download and /preview: render tailored content into the
    selected template (built-in Jinja + Playwright, or uploaded DOCX fill).
    """
    tailored = file_utils.load_tailored_resume(file_id)
    if tailored is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No tailored resume found for this file_id. Please generate one first.",
        )

    record = get_latest_resume_record(file_id)
    if record is None or record.template_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No resume template was selected for this file. Please tailor again after picking a template.",
        )
    template = get_template_by_id(record.template_id)
    if template is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="The selected resume template no longer exists.")

    pdf_path = file_utils.get_tailored_pdf_path(file_id)
    with perf.stage("PDF Generation"):
        # Built-ins use their coded gallery layout. Any uploaded file is
        # rendered from that file's own style, never from a Jinja layout
        # picked because the filename contains "nemanja" or "aleksandra".
        named_layout = resolve_render_layout_slug(template)
        source_path = getattr(template, "source_path", None)
        if named_layout:
            pdf_bytes = await render_pdf(named_layout, tailored)
        elif source_path and not getattr(template, "is_builtin", False):
            pdf_bytes = await render_uploaded_template_pdf(
                file_id=file_id,
                template=template,
                tailored=tailored,
                work_dir=file_utils.get_file_dir(file_id),
            )
            if pdf_bytes is None:
                jinja_file = ensure_uploaded_jinja_layout(template)
                pdf_bytes = await render_pdf_from_file(jinja_file, tailored) if jinja_file else None
        elif template_has_jinja_layout(template):
            pdf_bytes = await render_pdf(template.slug, tailored)
        else:
            pdf_bytes = None
    if pdf_bytes is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=(
                "Could not render the resume PDF for this template. "
                "Install Chrome/Edge or run `playwright install chromium`, then try again."
            ),
        )
    pdf_path.write_bytes(pdf_bytes)
    return pdf_path, record


@router.get("/preview/{file_id}")
async def preview_resume_pdf(
    file_id: str,
    user: UserPublic = Depends(get_approved_user),
) -> FileResponse:
    """Live in-app preview: renders the tailored resume with the exact same
    Jinja2 + Playwright pipeline used by /download, and serves it inline
    (Content-Disposition: inline) so the frontend can embed it directly in
    an <iframe>. This guarantees the preview is pixel-identical to the
    downloaded PDF - unlike a hand-rolled HTML preview, it also correctly
    reflects the templates' print-only @page rules (margins, pagination,
    repeating headers) which only apply during PDF rendering."""
    _require_file_owner(file_id, user)
    perf = PerfReport(label=f"preview:{file_id}")
    perf.seed(file_utils.load_perf_stages(file_id))
    pdf_path, record = await _render_and_cache_pdf(file_id, perf)
    cv_stem = generate_resume_cv_stem(record.candidate_name)
    perf.log()
    return FileResponse(
        path=pdf_path,
        media_type="application/pdf",
        filename=f"{cv_stem}.pdf",
        content_disposition_type="inline",
    )


@router.post("/download/{file_id}")
async def download_resume(
    file_id: str,
    format: str = Query("pdf", pattern="^(pdf|docx)$", description="'pdf' (default) or 'docx'"),
    user: UserPublic = Depends(get_approved_user),
) -> FileResponse:
    """Steps 7-9: render the tailored content into the template selected at
    /tailor time (Jinja2 + Playwright -> PDF), and - only when
    format=docx - additionally convert that rendered PDF to an editable
    .docx via Word COM (app/services/docx_to_pdf.convert_to_docx).

    Returns a zip named `{Name}_{stack}_{company}.zip` containing
    `{Name}_{stack}_{company}/{Name}.{ext}` so Chrome can save it without
    a folder-picker dialog.
    """
    _require_file_owner(file_id, user)
    perf = PerfReport(label=f"download:{file_id}:{format}")
    perf.seed(file_utils.load_perf_stages(file_id))

    pdf_path, record = await _render_and_cache_pdf(file_id, perf)
    save_downloaded_cv(file_id, pdf_path.read_bytes())
    zip_stem = generate_resume_folder_name(record.candidate_name, record.main_stack, record.company_name)
    cv_stem = generate_resume_cv_stem(record.candidate_name)

    if format == "docx":
        source_path = file_utils.get_tailored_docx_path(file_id)
        with perf.stage("DOCX Generation"):
            filled = file_utils.get_file_dir(file_id) / "filled_template.docx"
            if filled.exists() and filled.stat().st_size > 0:
                shutil.copy2(filled, source_path)
                docx_ok = True
            else:
                docx_ok = await convert_to_docx(pdf_path, source_path)
        if not docx_ok:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Could not build the DOCX download. Try Download PDF, or install Microsoft Word for DOCX export.",
            )
        inner_name = f"{cv_stem}.docx"
    else:
        source_path = pdf_path
        inner_name = f"{cv_stem}.pdf"

    zip_path = file_utils.write_download_zip(file_id, zip_stem, inner_name, source_path, format)
    response = FileResponse(
        path=zip_path,
        media_type="application/zip",
        filename=f"{zip_stem}.zip",
        content_disposition_type="attachment",
    )

    with perf.stage("Response"):
        file_utils.save_perf_stages(file_id, perf.snapshot())

    perf.log()
    return response


@router.get("/history/{record_id}/download")
async def download_saved_resume(
    record_id: int,
    user: UserPublic = Depends(get_approved_user),
) -> Response:
    """Serve the PDF stored on download (see save_downloaded_cv)."""
    record = get_resume_record(record_id)
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Activity record not found.")
    if record.user_id != user.id and user.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You do not have access to this file.")
    if not record.cv_saved or not record.cv_pdf:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This CV has not been saved yet. Download it once from the tailor page first.",
        )
    if bool(getattr(record, "is_fake", False)):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This CV has not been saved yet. Download it once from the tailor page first.",
        )
    cv_stem = generate_resume_cv_stem(record.candidate_name)
    return Response(
        content=record.cv_pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{cv_stem}.pdf"'},
    )
