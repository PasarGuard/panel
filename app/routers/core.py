from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select

from app.db import AsyncSession, get_db
from app.db.crud.node import get_nodes
from app.db.models import Node, NodeStatus
from app.models.admin import AdminDetails
from app.models.certificate import CertificateFingerprintRequest, CertificateFingerprintResponse
from app.models.core import (
    BulkCoreSelection,
    CoreCreate,
    CoreResponse,
    CoreResponseList,
    CoresSimpleResponse,
    RemoveCoresResponse,
)
from app.models.node import NodeListQuery
from app.models.ordering import ReorderRequest
from app.models.reality_scan import RealityScanRequest, RealityScanResult
from app.operation import OperatorType
from app.operation.core import CoreOperation
from app.operation.node import NodeOperation
from app.utils import responses

from .authentication import require_permission
from .dependencies import get_core_list_query, get_core_simple_list_query

core_operator = CoreOperation(operator_type=OperatorType.API)
node_operator = NodeOperation(operator_type=OperatorType.API)
router = APIRouter(tags=["Core"], prefix="/api/core", responses={401: responses._401, 403: responses._403})


async def _core_node_ids(db: AsyncSession, core_ids: list[int]) -> list[int]:
    result = await db.scalars(select(Node.id).where(Node.core_config_id.in_(core_ids)))
    return list(result.all())


async def _restart_deleted_core_nodes(db: AsyncSession, node_ids: list[int]) -> None:
    if not node_ids:
        return

    nodes, _ = await get_nodes(
        db,
        query=NodeListQuery(
            ids=node_ids,
            status=[NodeStatus.connected, NodeStatus.connecting, NodeStatus.error],
        ),
        load_usage_logs=False,
    )
    await NodeOperation._release_read_session(db)
    await node_operator.connect_nodes_bulk(None, nodes, force_start=True)


@router.post("", response_model=CoreResponse, status_code=status.HTTP_201_CREATED)
async def create_core_config(
    new_core: CoreCreate,
    admin: AdminDetails = Depends(require_permission("cores", "create")),
    db: AsyncSession = Depends(get_db),
):
    """Create a new core configuration."""
    return await core_operator.create_core(db, new_core, admin)


@router.post("/reality-scan", response_model=RealityScanResult)
async def scan_reality_target(
    request: RealityScanRequest,
    _: AdminDetails = Depends(require_permission("cores", "read")),
):
    return await core_operator.scan_reality_target(request)


@router.post("/certificate-fingerprint", response_model=CertificateFingerprintResponse)
async def get_core_certificate_fingerprint(
    request: CertificateFingerprintRequest,
    admin: AdminDetails = Depends(require_permission("cores", "read")),
):
    """Hash a PEM string, a panel-local certificate file, or a live TLS server's leaf certificate.

    Provide exactly one source. Live probes support private node addresses and self-signed
    certificates. A retrieved fingerprint must be verified independently before trusting it.
    """
    if request.pem is None and not admin.is_owner:
        raise HTTPException(403, "Only the owner can inspect panel files or remote TLS endpoints")
    return await core_operator.certificate_fingerprint(request)


@router.put("s/order", status_code=status.HTTP_204_NO_CONTENT)
async def reorder_core_configs(
    payload: ReorderRequest,
    admin: AdminDetails = Depends(require_permission("cores", "update")),
    db: AsyncSession = Depends(get_db),
):
    """Persist the display order of core configurations."""
    await core_operator.reorder_cores(db, payload.ordered_ids, admin)


@router.get("/{core_id}", response_model=CoreResponse)
async def get_core_config(
    core_id: int, _: AdminDetails = Depends(require_permission("cores", "read")), db: AsyncSession = Depends(get_db)
) -> dict:
    """Get a core configuration by its ID."""
    return await core_operator.get_validated_core_config(db, core_id)


@router.put("/{core_id}", response_model=CoreResponse)
async def modify_core_config(
    core_id: int,
    restart_nodes: bool,
    modified_core: CoreCreate,
    admin: AdminDetails = Depends(require_permission("cores", "update")),
    db: AsyncSession = Depends(get_db),
):
    """Update an existing core configuration."""
    result = await core_operator.modify_core(db, core_id, modified_core, admin)

    if restart_nodes:
        # Nodes apply routing and outbound edits to the running Xray, so only
        # other edits need the Stop that forces a restart.
        await node_operator.restart_all_node(
            db=db, core_id=core_id, admin=admin, stop_first=not result.live_on_nodes, after_save=True
        )

    return result.core


@router.delete("/{core_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_core_config(
    core_id: int,
    restart_nodes: bool = False,
    admin: AdminDetails = Depends(require_permission("cores", "delete")),
    db: AsyncSession = Depends(get_db),
):
    """Delete a core configuration."""
    node_ids = await _core_node_ids(db, [core_id]) if restart_nodes else []
    await core_operator.delete_core(db, core_id, admin)

    await _restart_deleted_core_nodes(db, node_ids)

    return {}


@router.get("s", response_model=CoreResponseList)
async def get_all_cores(
    query=Depends(get_core_list_query),
    _: AdminDetails = Depends(require_permission("cores", "read")),
    db: AsyncSession = Depends(get_db),
):
    """Get a list of all core configurations."""
    return await core_operator.get_all_cores(db, query)


@router.get(
    "s/simple",
    response_model=CoresSimpleResponse,
    summary="Get lightweight core list",
    description="Returns only id and name for cores. Optimized for dropdowns and autocomplete.",
)
async def get_cores_simple(
    query=Depends(get_core_simple_list_query),
    _: AdminDetails = Depends(require_permission("cores", "read_simple")),
    db: AsyncSession = Depends(get_db),
):
    """Get lightweight core list with only id and name"""
    return await core_operator.get_cores_simple(db=db, query=query)


@router.post("/{core_id}/restart", status_code=status.HTTP_204_NO_CONTENT)
async def restart_core(
    core_id: int,
    admin: AdminDetails = Depends(require_permission("cores", "update")),
    db: AsyncSession = Depends(get_db),
):
    """restart nodes related to the core config"""

    await node_operator.restart_all_node(db=db, core_id=core_id, admin=admin)
    return {}


@router.post(
    "s/bulk/delete",
    response_model=RemoveCoresResponse,
    responses={400: responses._400, 403: responses._403, 404: responses._404},
)
async def bulk_delete_cores(
    bulk_cores: BulkCoreSelection,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("cores", "delete")),
):
    """Delete selected cores by ID."""
    node_ids = await _core_node_ids(db, list(bulk_cores.ids))
    response = await core_operator.bulk_remove_cores(db, bulk_cores, admin)
    await _restart_deleted_core_nodes(db, node_ids)
    return response
