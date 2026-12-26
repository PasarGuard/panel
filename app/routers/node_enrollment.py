from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse

from app.db import AsyncSession, get_db
from app.models.admin import AdminDetails
from app.models.node_enrollment import EnrollmentState, ImportConnection, Invitation, Issued
from app.operation import OperatorType
from app.operation.node_enrollment import EnrollmentOperation
from app.routers.authentication import get_current_session, oauth2_scheme, require_permission

router = APIRouter(prefix="/api/node-enrollments", tags=["Node"])
operator = EnrollmentOperation(OperatorType.API)
Database = Annotated[AsyncSession, Depends(get_db)]
Creator = Annotated[AdminDetails, Depends(require_permission("nodes", "create"))]
# An install command outlives a revoked API key, so keys can neither issue installations nor act on them.
SESSION_ONLY = [Depends(get_current_session)]
Credential = Annotated[str | None, Depends(oauth2_scheme)]


@router.post("", dependencies=SESSION_ONLY)
async def issue_node_installation(request: Invitation, admin: Creator, db: Database, response: Response) -> Issued:
    response.headers["Cache-Control"] = "no-store"
    return await operator.issue(db, request, admin)


@router.post("/import", dependencies=SESSION_ONLY)
async def import_node_connection(request: ImportConnection, admin: Creator, db: Database) -> EnrollmentState:
    return await operator.import_connection(db, request, admin)


@router.post("/pin/{node_id}", status_code=204)
async def pin_existing_node(
    node_id: int, db: Database, admin: AdminDetails = Depends(require_permission("nodes", "update"))
):
    await operator.pin_legacy(db, node_id, admin)


@router.get("/{invitation_id}", dependencies=SESSION_ONLY)
async def get_node_installation(
    invitation_id: str, admin: Creator, db: Database, response: Response
) -> EnrollmentState:
    response.headers["Cache-Control"] = "no-store"
    return await operator.state(db, invitation_id, admin)


@router.delete("/{invitation_id}", status_code=204, dependencies=SESSION_ONLY)
async def cancel_node_installation(invitation_id: str, admin: Creator, db: Database):
    await operator.cancel(db, invitation_id, admin)


async def _installer_body(request):
    # Bound unauthenticated input and avoid reflecting secrets in validation errors.
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 512 or not chunk.isascii():
            raise HTTPException(400, "Invalid installer payload")
        body.extend(chunk)
    return body.decode("ascii").strip()


@router.post("/{invitation_id}/progress", status_code=204)
async def report_node_installation(invitation_id: str, request: Request, token: Credential, db: Database):
    stage = await _installer_body(request)
    if stage not in ("1", "2", "3"):
        raise HTTPException(400, "Invalid stage")
    await operator.progress(db, invitation_id, token, int(stage))


@router.post("/{invitation_id}/complete", response_class=PlainTextResponse)
async def register_installed_node(invitation_id: str, request: Request, token: Credential, db: Database) -> str:
    await operator.complete(db, invitation_id, await _installer_body(request), token=token)
    return "registered"
