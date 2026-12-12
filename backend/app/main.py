"""
Vehicle Intelligence Assistant — FastAPI Application Entry Point

Configures:
- CORS middleware for frontend access
- Error handling for structured error responses
- Database lifecycle:
    Production → Supabase PostgreSQL (PostgREST via supabase-py)
    Local dev   → SQLite (when SUPABASE_URL is not set)
- Supabase Storage initialization
- ChromaDB vector index rebuild from persistent chunks on startup
- Health check endpoint
- Route registrations
"""

import asyncio
import logging
import uuid
import random
from time import monotonic
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.models.database import init_database, close_database, get_database, set_database
from app.models.schemas import HealthResponse
from app.routes import documents as document_routes
from app.routes import chat as chat_routes
from app.routes import auth as auth_routes
from app.services.document_service import DocumentService, document_path
from app.utils.logging import setup_logging, get_logger, request_id_context

logger = get_logger(__name__)


@asynccontextmanager
async def ready_backend(app: FastAPI):
    """Probe storage once and recover interrupted uploads after startup."""
    settings = get_settings()

    logger.info(
        "Starting %s v%s [env=%s]",
        settings.app_name,
        settings.app_version,
        settings.app_env,
    )

    # Ensure local upload directory always exists (fallback storage)
    Path(settings.upload_dir).mkdir(parents=True, exist_ok=True)

    # ── Database initialization ───────────────────────────────────────
    if settings.supabase_configured:
        logger.info("Supabase configured — connecting via PostgREST...")
        try:
            from app.services.supabase_client import get_supabase_client
            from app.models.supabase_database import init_supabase_database_sync

            sb_client = await asyncio.to_thread(get_supabase_client)
            def probe_schema():
                # Probe the columns used by the authenticated request path before accepting traffic.
                for table, columns in (("documents", "id,user_id,storage_path"), ("document_chunks", "id,metadata"),
                                       ("chat_requests", "user_id,request_id"), ("messages", "id"),
                                       ("conversations", "id,user_id")):
                    sb_client.table(table).select(columns).limit(1).execute()
                sb_client.storage.get_bucket(settings.supabase_storage_bucket)
            await asyncio.wait_for(asyncio.to_thread(probe_schema), timeout=20)
            sb_db = init_supabase_database_sync(sb_client)
            await sb_db.connect()
            set_database(sb_db)
            logger.info("supabase_ready")

        except Exception:
            raise RuntimeError("Supabase startup probe failed.") from None
    elif settings.allow_local_sqlite and settings.app_env.lower() == "development":
        Path(settings.database_path).parent.mkdir(parents=True, exist_ok=True)
        await init_database(settings.database_path)
        logger.info("SQLite initialized: %s", settings.database_path)

    else:
        raise RuntimeError("Supabase is required. Local SQLite requires explicit development configuration.")

    logger.info("model_configuration", extra={"extra_data": {"generation": settings.gemini_llm_model,
                "embedding": settings.gemini_embedding_model, "dimensions": settings.gemini_embedding_dimensions}})
    # ── Startup recovery: handle documents stuck in 'processing' ─────
    # On Render free-tier, background tasks are lost when the instance sleeps/restarts.
    # On startup, we find any stuck 'processing' docs and either retry or mark as error.
    # NOTE: VectorStore is NOT pre-loaded here — it is lazy-initialized on first request
    # to avoid loading the embedding model (Gemini API client) unnecessarily at startup.
    #
    # Documents are processed SEQUENTIALLY (not in parallel) with a delay between each
    # to avoid triggering the Gemini embedding-quota rate-limit cascade that occurs when
    # multiple documents fire simultaneous embedding API calls at startup.
    recovery_task = None
    try:
        db = get_database()
        stuck_rows = await db.fetch_all(
            "SELECT * FROM documents WHERE status = ?",
            ("processing",),
        )
        if stuck_rows:
            logger.warning(
                "⚠️  Found %d document(s) stuck in 'processing' — attempting sequential recovery...",
                len(stuck_rows),
            )
            service = DocumentService(db)

            async def _sequential_recovery(rows, svc):
                """
                Re-process stuck documents one at a time.

                Runs as a single background task (via asyncio.create_task) so startup
                is not blocked, but each document is awaited to completion before the
                next one starts. A 5-second sleep between documents gives the Gemini
                embedding API headroom to reset its per-minute request window.
                """
                from app.routes.documents import _process_document
                for row in rows:
                    doc_id = row["id"]
                    try:
                        file_path = str(document_path(doc_id, row["file_type"]))
                    except ValueError:
                        logger.warning("invalid_recovery_reference")
                        continue
                    original_filename = row.get("original_filename", "unknown")
                    file_type = row.get("file_type", "")

                    if not row.get("user_id"):
                        continue
                    if file_path and not Path(file_path).is_file() and row.get("storage_path"):
                        from app.services.supabase_client import restore_original
                        try:
                            await asyncio.to_thread(restore_original, doc_id, row["storage_path"], file_path)
                        except Exception:
                            logger.warning("Original unavailable for recovery: %s", doc_id)
                            continue
                    if file_path and Path(file_path).is_file():
                        # File is on disk — re-process and await completion
                        logger.info(
                            "Recovery: re-processing document %s (%s)...",
                            doc_id, original_filename,
                        )
                        try:
                            await _process_document(
                                doc_id=doc_id,
                                file_path=file_path,
                                file_type=file_type,
                                original_filename=original_filename,
                                storage_path=row.get("storage_path"),
                                user_id=row.get("user_id"),  # preserve ownership
                            )
                        except Exception as proc_err:
                            logger.error(
                                "Recovery: processing failed for %s (%s): %s",
                                doc_id, original_filename, proc_err,
                            )
                        # Breathing room between documents — prevents Gemini RPM burst
                        await asyncio.sleep(5)
                    else:
                        # File missing (ephemeral disk was wiped) — mark as error immediately
                        logger.warning(
                            "Recovery: file missing for %s (%s) — marking as error.",
                            doc_id, original_filename,
                        )
                        await svc.update_document_status(
                            document_id=doc_id,
                            status="error",
                            error_message=(
                                "Processing was interrupted (server restart). "
                                "Please re-upload this document."
                            ),
                        )

            recovery_task = asyncio.create_task(_sequential_recovery(stuck_rows, service))

    except Exception as recovery_err:
        logger.error("Startup recovery failed: %s", recovery_err)

    yield

    # ── Shutdown ─────────────────────────────────────────────────────
    if recovery_task:
        recovery_task.cancel()
        await asyncio.gather(recovery_task, return_exceptions=True)
    await close_database()
    logger.info("Shutting down %s", settings.app_name)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    setup_logging(debug=settings.debug)
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=4))
    app.state.ready = False
    if not settings.is_production or not settings.supabase_configured:
        async with ready_backend(app):
            app.state.ready = True
            yield
            app.state.ready = False
        return

    stop = asyncio.Event()
    async def connect():
        attempt = 0
        while not stop.is_set():
            try:
                async with ready_backend(app):
                    app.state.ready = True
                    await stop.wait()
                    return
            except Exception as exc:
                attempt += 1
                logger.warning('startup_retry', extra={'extra_data': {'attempt': attempt, 'cause': type(exc).__name__}})
                await asyncio.sleep(min(30, 2**min(attempt, 5)) + random.random())
            finally:
                app.state.ready = False

    task = asyncio.create_task(connect())
    try:
        yield
    finally:
        stop.set()
        if not app.state.ready:
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def create_app() -> FastAPI:
    """Application factory."""
    settings = get_settings()

    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description=(
            "AI-powered Vehicle Intelligence Assistant using "
            "Retrieval-Augmented Generation (RAG) with Google Gemini."
        ),
        docs_url="/docs" if not settings.is_production else None,
        redoc_url="/redoc" if not settings.is_production else None,
        lifespan=lifespan,
    )

    # ── CORS ─────────────────────────────────────────────────────────
    # The frontend always sends `Authorization: Bearer <token>` (a credentialed
    # request). Browsers block credentialed requests when allow_origins=["*"].
    # So we ALWAYS use the explicit origin list, never wildcard, and always
    # enable allow_credentials=True.
    #
    # Dev list (from config): localhost:5173, localhost:3000
    # Prod list (from config): + production Render URL
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,   # explicit list — never "*"
        allow_credentials=True,                 # required for Authorization header
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ── Global Error Handlers ────────────────────────────────────────

    @app.exception_handler(404)
    async def not_found_handler(request: Request, exc):
        return JSONResponse(
            status_code=404,
            content={
                "error": "Not Found",
                "detail": str(exc.detail) if hasattr(exc, "detail") else "Resource not found",
                "status_code": 404,
            },
        )

    @app.exception_handler(422)
    async def validation_error_handler(request: Request, exc):
        return JSONResponse(
            status_code=422,
            content={
                "error": "Validation Error",
                "detail": str(exc) if not hasattr(exc, "detail") else str(exc.detail),
                "status_code": 422,
            },
        )

    @app.exception_handler(500)
    async def internal_error_handler(request: Request, exc):
        logger.error("Internal server error: %s", type(exc).__name__)
        return JSONResponse(
            status_code=500,
            content={
                "error": "Internal Server Error",
                "detail": "An unexpected error occurred. Please try again.",
                "status_code": 500,
            },
        )

    # ── Health Check ─────────────────────────────────────────────────

    @app.middleware("http")
    async def log_request(request, call_next):
        request_id = uuid.uuid4().hex
        context_token = request_id_context.set(request_id)
        started = monotonic()
        status = 500
        try:
            if request.url.path.startswith("/api/") and not app.state.ready and request.method != "OPTIONS":
                response = JSONResponse({"detail": "Backend is starting. Please retry."}, status_code=503,
                                        headers={"Retry-After": "5"})
                origin = request.headers.get("origin")
                if origin in settings.cors_origins:
                    response.headers["Access-Control-Allow-Origin"] = origin
                    response.headers["Vary"] = "Origin"
            else:
                try:
                    response = await call_next(request)
                except Exception as exc:
                    logger.error("request_failed", extra={"extra_data": {"cause": type(exc).__name__}})
                    response = JSONResponse({"detail": "An unexpected error occurred."}, status_code=500)
            status = response.status_code
            response.headers["X-Request-ID"] = request_id
            return response
        finally:
            logger.info("http_response", extra={"extra_data": {"request_id": request_id, "status": status,
                        "route": getattr(request.scope.get("route"), "path", "unknown"),
                        "duration_ms": round((monotonic()-started)*1000)}})
            request_id_context.reset(context_token)

    @app.get("/ping", tags=["System"])
    async def ping():
        return {"status": "alive"}

    @app.get("/health", tags=["System"], response_model=HealthResponse)
    async def health_check() -> HealthResponse:
        """Health check endpoint. Used by Render to verify the service is alive."""
        try:
            db = get_database()
            if not app.state.ready or not settings.gemini_api_key:
                raise ValueError("Gemini configuration missing")
            result = await asyncio.wait_for(db.fetch_one("SELECT COUNT(*) as count FROM documents"), 6)
            doc_count = result["count"]
        except Exception:
            logger.warning("readiness_failed")
            return JSONResponse({"status": "unavailable"}, status_code=503)

        return HealthResponse(
            status="healthy",
            app=settings.app_name,
            version=settings.app_version,
            environment=settings.app_env,
            timestamp=datetime.now(timezone.utc).isoformat(),
            documents_count=doc_count,
        )

    @app.get("/", tags=["System"])
    async def root():
        """Root endpoint with API information."""
        return {
            "message": f"Welcome to {settings.app_name} API",
            "version": settings.app_version,
            "docs": "/docs",
            "health": "/health",
        }

    # ── Routes ───────────────────────────────────────────────────────
    app.include_router(
        document_routes.router,
        prefix="/api/documents",
        tags=["Documents"],
    )
    app.include_router(
        chat_routes.router,
        prefix="/api/chat",
        tags=["Chat"],
    )
    app.include_router(
        auth_routes.router,
        prefix="/api/auth",
        tags=["Auth"],
    )

    return app


app = create_app()
