from pathlib import Path
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse

from typing import Optional
from config import AppSettings, load_settings, settings
from persona import *  # noqa
from jester_core import (
    ContextBuilder,
    InMemoryQuotaService,
    OutputFilter,
    PersonaManager,
    SQLiteQuotaService,
)
from llm_provider import get_llm_provider
from conversation import InMemoryStore, SQLiteConversationStore
from .routes import create_api_router


def create_app(app_settings: Optional[AppSettings] = None) -> FastAPI:
    active_settings = app_settings or load_settings()

    app = FastAPI(
        title="JESTER - Standalone Court Jester AI Service",
        description="Provider-agnostic witty royal court jester conversation microservice",
        version="0.3.0",
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    persona_manager = PersonaManager(persona_dir=active_settings.persona_dir)
    output_filter = OutputFilter(additional_patterns=persona_manager.get_strip_patterns())

    context_builder = ContextBuilder(
        persona_manager=persona_manager,
        max_history_messages=active_settings.conversation.max_history_messages,
    )

    llm_provider = get_llm_provider(active_settings)

    storage_mode = getattr(active_settings, "storage", None)
    use_sqlite = storage_mode is not None and str(storage_mode.mode).lower() == "sqlite"

    if use_sqlite:
        raw_path = Path(storage_mode.sqlite_path)
        db_file = raw_path if raw_path.is_absolute() else (active_settings.project_root / raw_path)
        db_file.parent.mkdir(parents=True, exist_ok=True)
        memory = SQLiteConversationStore(
            db_path=db_file,
            max_messages_per_conversation=max(100, active_settings.conversation.max_history_messages * 5),
        )
        quota_service = SQLiteQuotaService(
            db_path=db_file,
            free_questions_limit=active_settings.quota.free_questions_limit,
            gift_questions_limit=active_settings.quota.gift_questions_limit,
            promo_gift_enabled=active_settings.quota.promo_gift_enabled,
            enforce=active_settings.quota.enforce_quota,
        )
    else:
        memory = InMemoryStore()
        quota_service = InMemoryQuotaService(
            free_questions_limit=active_settings.quota.free_questions_limit,
            gift_questions_limit=active_settings.quota.gift_questions_limit,
            promo_gift_enabled=active_settings.quota.promo_gift_enabled,
            enforce=active_settings.quota.enforce_quota,
        )

    api_router = create_api_router(
        persona_manager=persona_manager,
        context_builder=context_builder,
        llm_provider=llm_provider,
        memory=memory,
        output_filter=output_filter,
        quota_service=quota_service,
        api_key=active_settings.security.api_key,
        require_auth=active_settings.security.require_auth,
    )
    app.include_router(api_router)

    app.state.llm_provider = llm_provider
    app.state.quota_service = quota_service
    app.state.memory = memory
    app.state.context_builder = context_builder
    app.state.persona_manager = persona_manager

    frontend_dir = active_settings.project_root / "frontend"
    if frontend_dir.exists():
        app.mount("/static", StaticFiles(directory=str(frontend_dir)), name="static")

        @app.get("/", include_in_schema=False)
        async def serve_index():
            return FileResponse(frontend_dir / "index.html")

    return app


app = create_app()
