"""Read-only HTTP access to files under a session workspace."""
import mimetypes

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from ..storage.session import SessionStore


def workspace_file_router(store: SessionStore) -> APIRouter:
    router = APIRouter()
    route = "/{session_id}/workspace/{file_path:path}"

    @router.api_route(store.root.as_posix() + route, methods=["GET", "HEAD"], include_in_schema=False)
    @router.api_route("/api/sessions" + route, methods=["GET", "HEAD"], include_in_schema=False)
    def content(session_id: str, file_path: str):
        try:
            root = store.path(session_id) / "workspace"
            path = (root / file_path).resolve()
            if not path.is_relative_to(root) or not path.is_file():
                raise HTTPException(404, "Workspace file not found")
        except (OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(404, "Workspace file not found") from exc
        media_type = ("text/plain" if path.suffix.lower() in {".md", ".markdown"}
                      else mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        inline = (media_type.startswith("text/") and media_type != "text/html") or media_type in {
            "application/pdf", "image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "image/bmp",
        }
        return FileResponse(path, media_type=media_type, filename=path.name,
                            content_disposition_type="inline" if inline else "attachment",
                            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})

    return router
