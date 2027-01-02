from fastapi import APIRouter

from app.api import (
    annotations,
    assistant,
    bank,
    capabilities,
    conversations,
    courses,
    dashboard,
    documents,
    execution,
    exercise,
    imports,
    math,
    mindmap,
    quiz,
    relay,
    revisit,
    runtime,
    search,
    settings,
    solve,
    study,
    system,
)

api_router = APIRouter(prefix="/api")
api_router.include_router(capabilities.router)
api_router.include_router(imports.router)  # /courses/import 需先于 /courses/{id} 注册
api_router.include_router(settings.router)
api_router.include_router(courses.router)
api_router.include_router(documents.router)
api_router.include_router(annotations.router)
api_router.include_router(conversations.router)
api_router.include_router(dashboard.router)
api_router.include_router(execution.router)
api_router.include_router(exercise.router)
api_router.include_router(quiz.router)
api_router.include_router(revisit.router)
api_router.include_router(bank.router)
api_router.include_router(mindmap.router)
api_router.include_router(math.router)
api_router.include_router(runtime.router)
api_router.include_router(study.router)
api_router.include_router(search.router)
api_router.include_router(system.router)
api_router.include_router(assistant.router)
api_router.include_router(solve.router)
api_router.include_router(relay.router)

