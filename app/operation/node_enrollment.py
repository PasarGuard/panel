"""One-time, endpoint-bound node registration."""

import hashlib
import secrets
import shlex
import time
from uuid import uuid4

from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from app.db.base import begin_immediate_if_sqlite
from app.db.crud.admin import build_admin_details, get_admin_by_id
from app.db.crud.node import create_node
from app.db.models import AdminStatus, Node, NodeEnrollment
from app.models.node import NodeCreate, NodeModify
from app.models.node_enrollment import Endpoint, EnrollmentState, Invitation, Issued, decode_connection
from app.nats.node_rpc import node_nats_client
from app.node import NodeManager, type_map
from app.node.bridge import create_node as create_probe
from app.operation.node import NodeOperation
from app.operation.permissions import PermissionDenied, enforce_permission
from app.utils.crypto import hash_api_key, verify_api_key
from config import auth_settings, runtime_settings

# Content-addressed pg-node.sh from PasarGuard/scripts. Release scripts before panel.
INSTALLER_BLOB = "b67769da7afdb3fcffb9097eb808ba2ac8a5f48d"
INSTALLER_SHA256 = "52382f2f7fa9aa58c20dc3df554a652bad79b16dd4c416b15364f08ce6f9b33e"


def install_command(settings: Invitation, invitation_id: str, secret: str, progress: str) -> str:
    options = [
        "install",
        "-y",
        "--self-signed",
        "--service-port",
        str(settings.port),
        "--use-" + settings.connection_type.value,
        "--enroll",
        settings.address,
    ]
    if settings.api_port:
        options.extend(["--install-service", "--api-port", str(settings.api_port)])
    else:
        options.append("--no-install-service")
    url = f"{settings.panel_url}/api/node-enrollments/{invitation_id}" if settings.panel_url else ""
    if not url:
        secret = progress = ""
    return (
        '(set -e; d=$(mktemp -d); trap \'rm -rf "$d"\' EXIT; cd "$d"; '
        "curl -qfsS --proto '=https' -H 'Accept: application/vnd.github.raw+json' "
        f"https://api.github.com/repos/PasarGuard/scripts/git/blobs/{INSTALLER_BLOB} -o pg-node.sh; "
        f"echo '{INSTALLER_SHA256}  pg-node.sh' | sha256sum -c -; "
        f"bash pg-node.sh {shlex.join(options)}) <<'PG_JOIN'\n{url}\n{secret}\n{progress}\nPG_JOIN"
    )


def reservation_for(address, port):
    return hashlib.sha256(f"{address}:{port}".encode()).hexdigest()


def endpoint(settings):
    return {key: settings[key] for key in Endpoint.model_fields}


class EnrollmentOperation(NodeOperation):
    async def issue(self, db, request: Invitation, admin) -> Issued:
        await self.get_validated_core_config(db, request.core_config_id)
        now = int(time.time())
        await db.execute(delete(NodeEnrollment).where(NodeEnrollment.expires < now - 86400))
        await db.execute(
            update(NodeEnrollment)
            .where(NodeEnrollment.expires <= now, NodeEnrollment.reservation.is_not(None))
            .values(reservation=None)
        )
        settings = request.model_dump(mode="json", exclude={"panel_url"})
        reservation = reservation_for(request.address, request.port)
        # The command is shown only once. An admin who lost it, e.g. by closing the dialog, gets a new one, which
        # replaces the unfinished installation; another admin's stays.
        await db.execute(
            delete(NodeEnrollment).where(
                NodeEnrollment.reservation == reservation,
                NodeEnrollment.node_id.is_(None),
                NodeEnrollment.admin_id == admin.id,
                NodeEnrollment.username == admin.username,
            )
        )
        # After the delete, which waits for a registration that is just finishing.
        if await db.scalar(
            select(Node.id).where(
                (Node.name == request.name) | ((Node.address == request.address) & (Node.port == request.port))
            )
        ):
            await self.raise_error("Node name or endpoint already in use", 409, db)
        secret = "pg_join_" + secrets.token_urlsafe(32)
        progress = "pg_status_" + secrets.token_urlsafe(32)
        row = NodeEnrollment(
            id=uuid4().hex,
            admin_id=admin.id,
            username=admin.username,
            settings=settings,
            claim_hash=hash_api_key(secret),
            progress_hash=hash_api_key(progress),
            expires=now + 1800,
            stage=0,
            updated=now,
            reservation=reservation,
        )
        db.add(row)
        try:
            await db.commit()
        except IntegrityError:
            await self.raise_error("There is already a pending installation for this endpoint", 409, db)
        return Issued(id=row.id, command=install_command(request, row.id, secret, progress), expires=row.expires)

    async def _owned(self, db, invitation_id, admin, *, lock=False):
        row = await db.get(NodeEnrollment, invitation_id, with_for_update=lock, populate_existing=True)
        if not row or (row.admin_id, row.username) != (admin.id, admin.username):
            await self.raise_error("Installation not found", 404, db)
        return row

    async def state(self, db, invitation_id, admin):
        row = await self._owned(db, invitation_id, admin)
        status = message = None
        if row.node_id:
            node = (await db.execute(select(Node.status, Node.message).where(Node.id == row.node_id))).one_or_none()
            status, message = node or (None, None)
        return EnrollmentState(
            stage=row.stage,
            updated=row.updated,
            expires=row.expires,
            node_id=row.node_id,
            status=status,
            message=message or None,
        )

    async def cancel(self, db, invitation_id, admin):
        await begin_immediate_if_sqlite(db)
        row = await self._owned(db, invitation_id, admin, lock=True)
        if row.node_id:
            await self.raise_error("Installation already registered", 409, db)
        await db.delete(row)
        await db.commit()

    async def progress(self, db, invitation_id, token, stage):
        row = await db.get(NodeEnrollment, invitation_id)
        if not row or not token or not verify_api_key(token, row.progress_hash):
            await self.raise_error("Invalid progress credential", 403, db)
        # Only three increasing stages can ever write to this invitation.
        now = int(time.time())
        if row.stage >= stage or row.node_id or row.expires <= now:
            return
        await db.execute(
            update(NodeEnrollment)
            .where(
                NodeEnrollment.id == invitation_id,
                NodeEnrollment.stage < stage,
                NodeEnrollment.node_id.is_(None),
                NodeEnrollment.expires > now,
            )
            .values(stage=stage, updated=now)
        )
        await db.commit()

    async def _authorize_installer(self, db, row, token):
        if not row or not token or row.expires <= time.time() or not verify_api_key(token, row.claim_hash):
            await self.raise_error("Invalid or expired invitation", 403, db)
        if row.admin_id is None:
            if row.username in auth_settings.sudoers:
                return
        else:
            owner = await get_admin_by_id(db, row.admin_id, load_users=False, load_usage_logs=False)
            if owner and owner.username == row.username and owner.status != AdminStatus.disabled:
                try:
                    enforce_permission(build_admin_details(owner), "nodes", "create")
                    return
                except PermissionDenied:
                    pass
        await self.raise_error("Invitation issuer no longer authorized", 403, db)

    async def complete(self, db, invitation_id, value, *, token=None, admin=None):
        try:
            connection = decode_connection(value)
        except ValueError:
            await self.raise_error("Invalid node connection string", 400)
        digest = hashlib.sha256(value.strip().encode()).hexdigest()
        if admin is None:
            # Reject unknown callers before taking the SQLite writer lock.
            candidate = await db.get(NodeEnrollment, invitation_id)
            if not candidate or not token or not verify_api_key(token, candidate.claim_hash):
                await self.raise_error("Invalid invitation", 403, db)
        await begin_immediate_if_sqlite(db)
        if admin is None:
            row = await db.get(NodeEnrollment, invitation_id, with_for_update=True, populate_existing=True)
            await self._authorize_installer(db, row, token)
        else:
            row = await self._owned(db, invitation_id, admin, lock=True)
        if row.node_id:
            if row.receipt != digest:
                await self.raise_error("Installation already registered with different credentials", 409, db)
            return row.node_id
        fields = connection.model_dump(mode="json")
        if endpoint(fields) != endpoint(row.settings):
            await self.raise_error("Connection does not match the reserved endpoint", 409, db)
        data = NodeCreate.model_validate(row.settings | fields)
        await self.get_validated_core_config(db, data.core_config_id)
        # An expired invitation may have lost its endpoint to a newer one. Take it back
        # before the node lookup, so only one of them can register the endpoint.
        row.reservation = reservation_for(data.address, data.port)
        try:
            await db.flush()
        except IntegrityError:
            await self.raise_error("There is already a pending installation for this endpoint", 409, db)
        # A locking read, because MySQL would otherwise answer from the snapshot taken before the flush.
        if await db.scalar(
            select(Node.id).where(Node.address == data.address, Node.port == data.port).limit(1).with_for_update()
        ):
            await self.raise_error("Endpoint already registered", 409, db)
        row.receipt = digest
        row.updated = int(time.time())
        try:
            node = await create_node(db, data, enrollment=row)
        except IntegrityError:
            await self.raise_error("Node name or endpoint already in use", 409, db)
        await self.activate_created_node(db, node, row.username)
        return node.id

    async def import_connection(self, db, request, admin):
        value = request.connection.get_secret_value()
        invitation_id = request.invitation_id
        if not invitation_id:
            try:
                connection = decode_connection(value)
            except ValueError:
                await self.raise_error("Invalid node connection string", 400)
            settings = Invitation(
                **request.model_dump(include={"name", "core_config_id", "keep_alive"}),
                **endpoint(connection.model_dump()),
            )
            # A user may close the dialog before a failed POST or lost response.
            # Only reuse this admin's exact endpoint or an identical completed receipt.
            receipt = hashlib.sha256(value.strip().encode()).hexdigest()
            reservation = reservation_for(connection.address, connection.port)
            previous = await db.scalar(
                select(NodeEnrollment)
                .where(
                    NodeEnrollment.username == admin.username,
                    NodeEnrollment.admin_id == admin.id,
                    (NodeEnrollment.reservation == reservation) | (NodeEnrollment.receipt == receipt),
                )
                .order_by(NodeEnrollment.updated.desc())
                .limit(1)
            )
            if previous:
                changed = (
                    previous.settings["name"] != request.name
                    or previous.settings["core_config_id"] != request.core_config_id
                )
                if not previous.node_id:
                    # The dashboard does not send keep_alive. Only an explicit value can conflict.
                    changed |= (
                        "keep_alive" in request.model_fields_set
                        and previous.settings["keep_alive"] != request.keep_alive
                    )
                    if previous.expires <= time.time():
                        changed |= endpoint(previous.settings) != endpoint(settings.model_dump(mode="json"))
                        if changed:
                            # Issuing a new invitation releases this expired reservation.
                            previous = None
                if previous and changed:
                    await self.raise_error(
                        "Use the original installation name, core and keep-alive for this endpoint", 409, db
                    )
            if previous:
                invitation_id = previous.id
            else:
                invitation_id = (await self.issue(db, settings, admin)).id
        await self.complete(db, invitation_id, value, admin=admin)
        return await self.state(db, invitation_id, admin)

    async def pin_legacy(self, db, node_id, admin):
        node = await self.get_validated_node(db, node_id)
        if node.certificate_sha256 or not node.server_ca:
            await self.raise_error("Select a legacy PEM node", 409)
        signature = connection_digest(node)
        try:
            fingerprint = legacy_fingerprint(node.server_ca)
        except ValueError, InvalidSignature, UnsupportedAlgorithm:
            await self.raise_error("A single self-signed certificate is required", 400)
        try:
            if runtime_settings.role.runs_node:
                matched = await verify_legacy(node, fingerprint)
            else:
                result = await node_nats_client.request(
                    "verify_legacy_node",
                    {"node_id": node_id, "fingerprint": fingerprint, "connection": signature},
                )
                matched = result["matched"]
        except Exception:
            matched = False
        if not matched:
            await self.raise_error("Could not verify the saved certificate on all enabled ports. PEM unchanged.", 409)
        await begin_immediate_if_sqlite(db)
        current = await db.get(Node, node_id, populate_existing=True, with_for_update=True)
        if not current or signature != connection_digest(current):
            await self.raise_error("Node changed during verification", 409, db)
        await self.modify_node(db, node_id, NodeModify(server_ca="", certificate_sha256=fingerprint), admin)


def connection_digest(node):
    return hashlib.sha256(repr(NodeManager._connection_signature(node)).encode()).hexdigest()


def legacy_fingerprint(pem):
    certs = x509.load_pem_x509_certificates(pem.encode())
    if len(certs) != 1:
        raise ValueError("Certificate bundle")
    cert = certs[0]
    cert.verify_directly_issued_by(cert)
    return cert.fingerprint(hashes.SHA256()).hex()


async def verify_legacy(node, fingerprint):
    """Use a fresh pinned bridge through the saved proxy, without starting or stopping a core."""
    if node.certificate_sha256 or legacy_fingerprint(node.server_ca) != fingerprint:
        return False
    probe = create_probe(
        type_map[node.connection_type],
        address=node.address,
        port=node.port,
        api_port=node.api_port,
        api_key=node.api_key,
        proxy=node.proxy_url,
        certificate_sha256=fingerprint,
    )
    try:
        return await probe.info(timeout=5) is not None and (not node.api_port or await probe.check_connectivity())
    finally:
        await probe.aclose()
