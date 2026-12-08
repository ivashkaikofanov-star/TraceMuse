import json
import logging
from contextlib import asynccontextmanager
from typing import Literal, get_args
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, StrictBool
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .audits import (
    MAX_FILES,
    AuditUnavailable,
    delete_audit,
    display_filename,
    get_audit,
    get_batch,
    list_audits,
    manual_search_image,
    original,
    record_source_evidence,
    recover_uploads,
    retry_image,
    run_audit,
)
from .config import AIProvider, BACKEND_DIR, settings
from .build_info import backend_revision, runtime_build
from .db import connect, database_path, init_db
from .deepseek import (
    active_provider,
    choose_provider,
    configure_provider,
    connection_settings,
    has_key,
    is_configured,
    legacy_tls_compatibility,
    list_models,
    migrate_legacy_profile,
    provider_choices,
    provider_override,
    test_connection,
)
from .diagnostics import search_checks, search_readiness
from .evidence import LEGAL_REGISTRIES
from .extraction import ExtractionError, presentation_links
from .progress import audit_progress, start_progress
from .report import render_pdf

logger = logging.getLogger(__name__)
LOCAL_HOSTS = ["localhost", "127.0.0.1", "[::1]"]
DEV_ORIGINS = ["http://localhost:5173", "http://127.0.0.1:5173"]
BODY_LIMIT_MESSAGE = "Общий размер загрузки превышает допустимый предел."
DIST_DIR = BACKEND_DIR.parent / "frontend" / "dist"
IntendedUse = Literal[
    "unspecified",
    "noncommercial",
    "commercial",
    "redistribute_modified",
    "commercial_modified",
]


@asynccontextmanager
async def lifespan(_: FastAPI):
    backend_revision()
    init_db()
    migrate_legacy_profile()
    recover_uploads()
    yield


app = FastAPI(
    title="TraceMuse API",
    description="Локальный API предварительного аудита цифровых материалов.",
    version="0.2.0",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=DEV_ORIGINS,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Content-Type", "X-TraceMuse-Progress"],
)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=LOCAL_HOSTS)


class AuditOptions(BaseModel):
    online_search: StrictBool = False
    ai_analysis: StrictBool = False
    reverse_search: StrictBool | None = None
    intended_use: IntendedUse = "unspecified"
    use_cache: StrictBool = True


class ImageRetryOptions(BaseModel):
    use_cache: StrictBool = False
    reference_url: str | None = Field(default=None, max_length=2048)


class SourceCheckOptions(BaseModel):
    reference_url: str = Field(min_length=1, max_length=2048)


class ProviderSettings(BaseModel):
    api_key: str | None = Field(default=None, max_length=512)
    model: str | None = Field(default=None, max_length=140)
    base_url: str | None = Field(default=None, max_length=512)
    label: str | None = Field(default=None, max_length=60)
    json_mode: bool | None = None
    tls_compatibility: StrictBool | None = None


class ActiveProvider(BaseModel):
    provider: AIProvider | Literal["off"]


@app.exception_handler(RequestValidationError)
async def protect_secret_validation(request: Request, error: RequestValidationError):
    if request.method == "PUT" and request.url.path.startswith("/api/settings/"):
        return JSONResponse(
            {"detail": "Проверьте значения в настройках подключения."}, status_code=422
        )
    return await request_validation_exception_handler(request, error)


@app.middleware("http")
async def protect_local_requests(request: Request, call_next):
    if legacy_tls_compatibility() and (
        not request.client or request.client.host not in {"127.0.0.1", "::1"}
    ):
        return JSONResponse(
            {
                "detail": "Локальный режим подключения доступен только с этого компьютера."
            },
            status_code=403,
        )
    if request.method in {"POST", "PUT", "DELETE"} and request.url.path.startswith(
        "/api/"
    ):
        origin = request.headers.get("origin")
        if (
            origin
            and origin not in DEV_ORIGINS
            and origin != f"http://{request.headers.get('host')}"
        ):
            return JSONResponse(
                {"detail": "Изменения доступны из локального интерфейса."},
                status_code=403,
            )
    return await call_next(request)


@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "service": "TraceMuse API",
        "database": str(database_path()),
        "max_upload_mb": settings.max_upload_mb,
        "max_files": MAX_FILES,
        "build": runtime_build(),
    }


@app.get("/api")
def api_info():
    return {
        "name": "TraceMuse",
        "version": "0.2.0",
        "stage": 2,
        "notice": "Локальный аудит материалов с опциональным поиском и ИИ.",
    }


@app.get("/api/audits")
def audits():
    return {"items": list_audits()}


def _run_batch(
    files: list[UploadFile],
    options: AuditOptions,
    reference_file: UploadFile | None,
    progress=None,
) -> dict:
    reference = None
    if progress:
        progress.update(
            files=len(files), phase="reference" if reference_file else "extraction"
        )
    if reference_file:
        try:
            reference = (
                display_filename(reference_file.filename or ""),
                presentation_links(reference_file.file, located=True),
            )
        except ExtractionError as exc:
            raise HTTPException(
                422, f"Проверьте презентацию со ссылками. {exc}"
            ) from exc
    items, errors = [], []
    batch_id = uuid4().hex if len(files) > 1 else None
    if batch_id:
        with connect() as conn:
            conn.execute(
                "INSERT INTO audit_batches (id, errors_json) VALUES (?, ?)",
                (batch_id, "[]"),
            )
    for position, file in enumerate(files):
        filename = file.filename or ""
        if progress:
            progress.start_file(position + 1, display_filename(filename))
        try:
            items.append(
                run_audit(
                    file.file,
                    filename,
                    options.online_search,
                    options.ai_analysis,
                    options.intended_use,
                    options.reverse_search,
                    reference=reference,
                    batch_id=batch_id,
                    batch_position=position if batch_id else None,
                    use_cache=options.use_cache,
                    progress=progress,
                )
            )
        except ExtractionError as exc:
            errors.append({"filename": filename, "message": str(exc)})
        except Exception as exc:
            logger.error("Audit failed (%s)", type(exc).__name__)
            errors.append(
                {
                    "filename": filename,
                    "message": "Не удалось обработать файл. Проверьте свободное место и повторите попытку.",
                }
            )
    if batch_id:
        with connect() as conn:
            if items:
                conn.execute(
                    "UPDATE audit_batches SET errors_json = ? WHERE id = ?",
                    (json.dumps(errors, ensure_ascii=False), batch_id),
                )
            else:
                conn.execute("DELETE FROM audit_batches WHERE id = ?", (batch_id,))
    return {
        "items": items,
        "errors": errors,
        **({"batch_id": batch_id} if batch_id and items else {}),
    }


def _bounded_multipart(request: Request, limit: int):
    if (
        request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        != "multipart/form-data"
    ):
        raise HTTPException(415, "Загрузите файлы в формате multipart/form-data.")
    wire_limit = limit + 512 * 1024
    raw_length = request.headers.get("content-length")
    if raw_length and (
        not raw_length.isascii() or not raw_length.isdecimal() or len(raw_length) > 12
    ):
        raise HTTPException(400, "Некорректный размер запроса.")
    if raw_length and int(raw_length) > wire_limit:
        raise HTTPException(413, BODY_LIMIT_MESSAGE)
    received = 0

    async def bounded_receive():
        nonlocal received
        message = await request.receive()
        received += len(message.get("body", b""))
        if received > wire_limit:
            raise MultiPartException(BODY_LIMIT_MESSAGE)
        return message

    return Request(request.scope, receive=bounded_receive)


@app.post(
    "/api/audits",
    status_code=201,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["files"],
                        "properties": {
                            "files": {
                                "type": "array",
                                "maxItems": MAX_FILES,
                                "items": {"type": "string", "format": "binary"},
                            },
                            "reference": {
                                "type": "string",
                                "format": "binary",
                                "description": "Презентация PPTX со ссылками на источники",
                            },
                            "online_search": {"type": "boolean", "default": False},
                            "ai_analysis": {"type": "boolean", "default": False},
                            "reverse_search": {
                                "type": "boolean",
                                "description": "По умолчанию включён вместе с онлайн-поиском",
                            },
                            "intended_use": {
                                "type": "string",
                                "enum": list(get_args(IntendedUse)),
                                "default": "unspecified",
                            },
                        },
                    }
                }
            },
        },
    },
)
async def create_audits(request: Request):
    progress = None
    if identity := request.headers.get("X-TraceMuse-Progress"):
        try:
            key = UUID(identity)
            if key.version != 4:
                raise ValueError
        except ValueError as exc:
            raise HTTPException(400, "Некорректный идентификатор проверки.") from exc
        try:
            progress = start_progress(key)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
    try:
        result = await _process_upload(request, progress)
    except BaseException as exc:
        if progress:
            detail = (
                exc.detail
                if isinstance(exc, HTTPException)
                else "Не удалось завершить проверку."
            )
            progress.finish(message=detail)
        raise
    if progress:
        progress.finish(result=result)
    return JSONResponse(result, status_code=201 if result["items"] else 422)


async def _process_upload(request, progress):
    limit = settings.max_upload_mb * 1024 * 1024
    bounded_request = _bounded_multipart(request, limit)
    try:
        async with bounded_request.form(
            max_files=MAX_FILES + 1, max_fields=5, max_part_size=1024
        ) as form:
            files = form.getlist("files")
            if not files or not all(isinstance(file, UploadFile) for file in files):
                raise HTTPException(400, "Выберите хотя бы один файл для проверки.")
            if len(files) > MAX_FILES:
                raise HTTPException(
                    400, f"За один раз можно проверить до {MAX_FILES} файлов."
                )
            if any(
                name not in {"files", "reference", *AuditOptions.model_fields}
                for name in form
            ):
                raise HTTPException(400, "Запрос содержит неизвестные поля.")
            if any(len(form.getlist(name)) > 1 for name in AuditOptions.model_fields):
                raise HTTPException(400, "Параметры проверки можно передать один раз.")
            references = form.getlist("reference")
            reference = form.get("reference")
            if len(references) > 1 or (
                references
                and (
                    not isinstance(reference, UploadFile)
                    or not (reference.filename or "").lower().endswith(".pptx")
                )
            ):
                raise HTTPException(
                    400, "Прикрепите одну презентацию со ссылками в формате PPTX."
                )
            uploads = [*files, *references]
            if sum(file.size or 0 for file in uploads) > limit:
                raise HTTPException(413, BODY_LIMIT_MESSAGE)
            flags = {
                name: form.get(name, "false")
                for name in ("online_search", "ai_analysis")
            }
            flags["reverse_search"] = form.get("reverse_search", flags["online_search"])
            flags["use_cache"] = form.get("use_cache", "true")
            if any(value not in ("true", "false") for value in flags.values()):
                raise HTTPException(
                    400, "Параметры согласия должны иметь значение true или false."
                )
            if flags["reverse_search"] == "true" and flags["online_search"] != "true":
                raise HTTPException(
                    400, "Обратный поиск требует включённого онлайн-поиска."
                )
            if reference and flags["online_search"] != "true":
                raise HTTPException(
                    400, "Для проверки презентации со ссылками включите онлайн-поиск."
                )
            intended_use = form.get("intended_use", "unspecified")
            if intended_use not in get_args(IntendedUse):
                raise HTTPException(
                    400, "Выберите поддерживаемый вариант использования материала."
                )
            options = AuditOptions(
                intended_use=intended_use,
                **{name: value == "true" for name, value in flags.items()},
            )
            return await run_in_threadpool(
                _run_batch, files, options, reference, progress
            )
    except HTTPException as exc:
        if exc.detail == BODY_LIMIT_MESSAGE:
            raise HTTPException(413, BODY_LIMIT_MESSAGE) from exc
        raise


@app.get("/api/audit-progress/{identity}")
def track_audit(identity: UUID):
    progress = audit_progress(identity)
    if progress is None:
        raise HTTPException(404, "Активная проверка не найдена.")
    return JSONResponse(progress, headers={"Cache-Control": "no-store"})


def require_audit(audit_id: int, *, diagnostic=False) -> dict:
    audit = get_audit(audit_id, diagnostic=diagnostic)
    if audit is None:
        raise HTTPException(404, "Проверка не найдена.")
    return audit


@app.get("/api/audits/{audit_id}")
def audit_detail(audit_id: int):
    return require_audit(audit_id)


@app.post("/api/audits/{audit_id}/rerun", status_code=201)
def rerun_audit(audit_id: int, options: AuditOptions = AuditOptions()):
    if options.reverse_search and not options.online_search:
        raise HTTPException(400, "Обратный поиск требует включённого онлайн-поиска.")
    try:
        with original(audit_id) as (stream, filename):
            return run_audit(
                stream,
                filename,
                options.online_search,
                options.ai_analysis,
                options.intended_use,
                options.reverse_search,
                use_cache=options.use_cache,
            )
    except KeyError as exc:
        raise HTTPException(404, "Проверка не найдена.") from exc
    except (ExtractionError, AuditUnavailable) as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/audits/{audit_id}/images/{image_id}/retry")
def rerun_image(
    audit_id: int, image_id: str, options: ImageRetryOptions = ImageRetryOptions()
):
    try:
        return retry_image(
            audit_id,
            image_id,
            use_cache=options.use_cache,
            reference_url=options.reference_url,
        )
    except KeyError as exc:
        raise HTTPException(404, "Проверка или изображение не найдены.") from exc
    except (ExtractionError, AuditUnavailable) as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/audits/{audit_id}/images/{image_id}/source")
def verify_image_source(audit_id: int, image_id: str, options: SourceCheckOptions):
    if not options.reference_url.strip():
        raise HTTPException(422, "Укажите ссылку на страницу изображения.")
    return rerun_image(
        audit_id,
        image_id,
        ImageRetryOptions(reference_url=options.reference_url.strip()),
    )


@app.get("/api/audits/{audit_id}/images/{image_id}/search-image")
def search_image_download(audit_id: int, image_id: str):
    try:
        data = manual_search_image(audit_id, image_id)
    except KeyError as exc:
        raise HTTPException(404, "Проверка или изображение не найдены.") from exc
    except (ExtractionError, AuditUnavailable) as exc:
        raise HTTPException(422, str(exc)) from exc
    return Response(
        data,
        media_type="image/jpeg",
        headers={
            "Content-Disposition": 'attachment; filename="TraceMuse-search.jpg"',
            "Cache-Control": "no-store",
        },
    )


@app.post("/api/audits/{audit_id}/images/{image_id}/source-evidence")
async def add_source_evidence(request: Request, audit_id: int, image_id: str):
    limit = 10 * 1024 * 1024
    bounded = _bounded_multipart(request, 2 * limit)
    try:
        async with bounded.form(max_files=2, max_fields=0) as form:
            photo, document = form.get("photo"), form.get("document")
            if not isinstance(photo, UploadFile) or not isinstance(
                document, UploadFile
            ):
                raise HTTPException(
                    400, "Прикрепите изображение и документ об условиях использования."
                )
            if (photo.size or 0) > limit or (document.size or 0) > limit:
                raise HTTPException(
                    413, "Размер каждого файла должен быть не больше 10 МБ."
                )
            return await run_in_threadpool(
                record_source_evidence,
                audit_id,
                image_id,
                await photo.read(limit),
                await document.read(limit),
            )
    except HTTPException as exc:
        if exc.detail == BODY_LIMIT_MESSAGE:
            raise HTTPException(413, BODY_LIMIT_MESSAGE) from exc
        raise
    except KeyError as exc:
        raise HTTPException(404, "Проверка или изображение не найдены.") from exc
    except (ExtractionError, AuditUnavailable) as exc:
        raise HTTPException(422, str(exc)) from exc


@app.delete("/api/audits/{audit_id}", status_code=204)
def remove_audit(audit_id: int):
    if not delete_audit(audit_id):
        raise HTTPException(404, "Проверка не найдена.")
    return Response(status_code=204)


@app.get("/api/audits/{audit_id}/report.json")
def json_report(audit_id: int):
    return Response(
        json.dumps(
            require_audit(audit_id, diagnostic=True), ensure_ascii=False, indent=2
        ),
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="TraceMuse-{audit_id}.json"'
        },
    )


@app.get("/api/audits/{audit_id}/report.pdf")
def pdf_report(audit_id: int):
    return Response(
        render_pdf(require_audit(audit_id, diagnostic=True)),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="TraceMuse-{audit_id}.pdf"'
        },
    )


@app.get("/api/batches/{batch_id}")
def batch_detail(batch_id: str):
    batch = get_batch(batch_id)
    if not batch:
        raise HTTPException(404, "Пакет проверок не найден.")
    return batch


@app.get("/api/batches/{batch_id}/report.pdf")
def batch_report(batch_id: str):
    batch = get_batch(batch_id, diagnostic=True)
    if not batch:
        raise HTTPException(404, "Пакет проверок не найден.")
    return Response(
        render_pdf(batch["items"], errors=batch["errors"]),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="TraceMuse-{batch_id}.pdf"'
        },
    )


@app.get("/api/settings")
def get_settings():
    provider = active_provider()
    choices = [
        {
            **connection_settings(name),
            "has_key": has_key(name),
            "configured": is_configured(name),
        }
        for name in provider_choices()
    ]
    return {
        "ai": next((item for item in choices if item["provider"] == provider), None),
        "active_provider": provider,
        "provider_override": bool(provider_override()),
        "providers": choices,
        "legal_registries": LEGAL_REGISTRIES,
        "deepseek_configured": has_key("deepseek"),
        "deepseek_model": connection_settings("deepseek")["model"],
        "search": search_readiness(),
    }


@app.put("/api/settings/active")
def set_active_provider(body: ActiveProvider):
    try:
        choose_provider(body.provider)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return get_settings()


@app.post("/api/settings/search-diagnostics")
def search_diagnostics():
    return {"checks": search_checks()}


@app.put("/api/settings/{provider}")
def set_provider_settings(
    provider: AIProvider, body: ProviderSettings, request: Request
):
    if body.tls_compatibility is True and (
        not request.client or request.client.host not in {"127.0.0.1", "::1"}
    ):
        raise HTTPException(
            403, "Режим совместимости можно включить только с этого компьютера."
        )
    try:
        configure_provider(provider, **body.model_dump())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except OSError:
        raise HTTPException(
            500,
            "Сохранить настройки не удалось. Проверьте доступ к локальному хранилищу.",
        ) from None
    return get_settings()


@app.post("/api/settings/{provider}/test")
def verify_provider(provider: AIProvider):
    return test_connection(provider)


@app.post("/api/settings/{provider}/models")
def available_models(provider: AIProvider):
    return list_models(provider)


if (DIST_DIR / "index.html").is_file():
    for directory in ("assets", "fonts"):
        if (DIST_DIR / directory).is_dir():
            app.mount(
                f"/{directory}",
                StaticFiles(directory=DIST_DIR / directory),
                name=directory,
            )

    @app.get("/")
    def frontend():
        return FileResponse(DIST_DIR / "index.html")
