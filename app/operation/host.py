import asyncio

from app import notification
from app.core.hosts import host_manager
from app.core.manager import core_manager
from app.db import AsyncSession
from app.db.crud.host import (
    create_host,
    get_host_by_id,
    get_hosts,
    modify_host,
    modify_hosts as crud_modify_hosts,
    remove_host,
    remove_hosts,
)
from app.db.models import ProxyHost
from app.models.admin import AdminDetails
from app.models.client_template import ClientTemplateType
from app.models.host import (
    BaseHost,
    BulkHostsActionResponse,
    BulkHostSelection,
    CreateHost,
    HostListQuery,
    HostPriorityUpdate,
    HostResponse,
    RemoveHostsResponse,
)
from app.operation import BaseOperation
from app.utils.logger import get_logger

logger = get_logger("host-operation")


class HostOperation(BaseOperation):
    async def get_hosts(self, db: AsyncSession, query: HostListQuery) -> list[HostResponse]:
        return [HostResponse.from_stored(host) for host in await get_hosts(db=db, query=query)]

    async def get_host(self, db: AsyncSession, host_id: int) -> HostResponse:
        return HostResponse.from_stored(await self.get_validated_host(db, host_id))

    async def validate_subscription_templates(self, db: AsyncSession, host: CreateHost) -> None:
        if not host.subscription_templates or host.subscription_templates.xray is None:
            return

        db_template = await self.get_validated_client_template(db, host.subscription_templates.xray)
        if db_template.template_type != ClientTemplateType.xray_subscription.value:
            await self.raise_error("Selected template must be an Xray subscription template", 400, db=db)

    @staticmethod
    def _download_host_id(host: BaseHost | ProxyHost) -> int | None:
        settings = host.transport_settings
        if isinstance(settings, dict):
            return (settings.get("xhttp_settings") or {}).get("download_settings")
        return settings.xhttp_settings.download_settings if settings and settings.xhttp_settings else None

    @classmethod
    def _dependent_hosts(cls, db_hosts: list[ProxyHost], host_ids: set[int]) -> list[ProxyHost]:
        """Return the hosts outside ``host_ids`` that use one of them as their xHTTP download host."""
        return [host for host in db_hosts if host.id not in host_ids and cls._download_host_id(host) in host_ids]

    async def check_download_hosts_unused(self, db: AsyncSession, host_ids: set[int]) -> None:
        """Refuse to delete a download host that a remaining host still uses."""
        if dependents := self._dependent_hosts(await get_hosts(db=db), host_ids):
            names = ", ".join(f'"{host.remark}" (id {host.id})' for host in dependents)
            await self.raise_error(
                f"Host is the xHTTP download host of {names}; remove it from their download settings first",
                409,
                db=db,
            )

    async def validate_ds_host(
        self,
        db: AsyncSession,
        host: BaseHost | ProxyHost,
        host_id: int | None = None,
        *,
        hosts_by_id: dict[int, ProxyHost | CreateHost] | None = None,
    ) -> None:
        if nested_host := self._download_host_id(host):
            if host_id and nested_host == host_id:
                await self.raise_error("download host cannot be the same as the host", 400, db=db)
            ds_host = hosts_by_id.get(nested_host) if hosts_by_id is not None else await get_host_by_id(db, nested_host)
            if not ds_host:
                await self.raise_error("download host not found", 404, db=db)
            if self._download_host_id(ds_host):
                await self.raise_error("download host cannot have a download host", 400, db=db)

    async def validate_mtproto_host(self, db: AsyncSession, host: CreateHost) -> None:
        """Refuse an MTProto host whose link type its core cannot serve."""
        inbound = await core_manager.get_inbound_by_tag(host.inbound_tag) if host.inbound_tag else None
        if not inbound or inbound.get("protocol") != "mtproto":
            return

        settings = host.transport_settings.mtproto_settings if host.transport_settings else None
        link_type = settings.link_type if settings else "auto"

        if link_type == "web":
            vhosts = {vhost["host"].strip().lower() for vhost in inbound.get("web_vhosts") or [] if vhost.get("host")}
            if not vhosts:
                await self.raise_error('Link type "web" needs a WEB vhost in the core, and it has none', 400, db=db)
            unknown = sorted(address for address in host.address if address.lower() not in vhosts)
            if unknown or not host.address:
                names = ", ".join(sorted(vhosts))
                await self.raise_error(
                    f'Link type "web" needs each address to be a WEB vhost host of the core ({names})', 400, db=db
                )
            return

        if not inbound.get("native", True):
            await self.raise_error(
                f'Link type "{link_type}" needs a native listener in the core, and it only has WEB listeners',
                400,
                db=db,
            )
        if link_type == "auto":
            return
        if not (inbound.get("modes") or {}).get(link_type):
            await self.raise_error(f'Link type "{link_type}" needs the "{link_type}" mode on in the core', 400, db=db)
        if link_type == "tls" and host.sni:
            tls_domains = inbound.get("tls_domains") or []
            domains = {domain.lower() for domain in tls_domains}
            if unknown := sorted(sni for sni in host.sni if sni.lower() not in domains):
                await self.raise_error(
                    f"SNI {', '.join(unknown)} is not a fake TLS domain of the core ({', '.join(tls_domains)})",
                    400,
                    db=db,
                )

    async def create_host(self, db: AsyncSession, new_host: CreateHost, admin: AdminDetails) -> BaseHost:
        await self.validate_subscription_templates(db, new_host)
        await self.validate_ds_host(db, new_host)

        await self.check_host_inbound_tags([new_host.inbound_tag])
        await self.validate_mtproto_host(db, new_host)

        db_host = await create_host(db, new_host)

        logger.info(f'Host "{db_host.id}" added by admin "{admin.username}"')

        host = HostResponse.from_stored(db_host)
        asyncio.create_task(notification.create_host(host, admin.username))

        await host_manager.add_host(db, db_host)

        return host

    async def modify_host(
        self, db: AsyncSession, host_id: int, modified_host: CreateHost, admin: AdminDetails
    ) -> BaseHost:
        await self.validate_subscription_templates(db, modified_host)
        await self.validate_ds_host(db, modified_host, host_id)

        if modified_host.inbound_tag:
            await self.check_host_inbound_tags([modified_host.inbound_tag])
            await self.validate_mtproto_host(db, modified_host)

        db_host = await self.get_validated_host(db, host_id)

        db_host = await modify_host(db=db, db_host=db_host, modified_host=modified_host)

        logger.info(f'Host "{db_host.id}" modified by admin "{admin.username}"')

        host = HostResponse.from_stored(db_host)
        asyncio.create_task(notification.modify_host(host, admin.username))

        db_hosts = await get_hosts(db=db)
        dependents = [
            h
            for h in db_hosts
            if ((h.transport_settings or {}).get("xhttp_settings") or {}).get("download_settings") == host_id
        ]
        await host_manager.add_hosts(db, [db_host, *dependents])

        return host

    async def remove_host(self, db: AsyncSession, host_id: int, admin: AdminDetails):
        db_host = await self.get_validated_host(db, host_id)
        await self.check_download_hosts_unused(db, {db_host.id})
        await remove_host(db, db_host)
        logger.info(f'Host "{db_host.id}" deleted by admin "{admin.username}"')

        host = HostResponse.from_stored(db_host)

        asyncio.create_task(notification.remove_host(host, admin.username))

        await host_manager.remove_host(host.id)

    async def update_priorities(
        self, db: AsyncSession, priorities: list[HostPriorityUpdate], admin: AdminDetails
    ) -> None:
        try:
            db_hosts = await get_hosts(db=db)
            hosts_by_id = {host.id: host for host in db_hosts}
            ids = [item.id for item in priorities]
            if len(ids) != len(set(ids)):
                await self.raise_error("Duplicate host IDs", 400, db=db)
            if any(host_id not in hosts_by_id for host_id in ids):
                await self.raise_error("Host not found", 404, db=db)
            for item in priorities:
                hosts_by_id[item.id].priority = item.priority
            await db.commit()
        except Exception:
            await db.rollback()
            raise

        await host_manager.add_hosts(db, await get_hosts(db=db))
        logger.info('Host priorities updated by admin "%s"', admin.username)
        asyncio.create_task(notification.modify_hosts(admin.username))

    async def modify_hosts(
        self, db: AsyncSession, modified_hosts: list[CreateHost], admin: AdminDetails
    ) -> list[HostResponse]:
        try:
            db_hosts = await get_hosts(db=db)
            hosts_by_id = {host.id: host for host in db_hosts}
            host_ids = [host.id for host in modified_hosts if host.id is not None]
            modified_ids = set(host_ids)
            if len(host_ids) != len(modified_ids):
                await self.raise_error("Duplicate host IDs", 400, db=db)
            final_hosts = hosts_by_id | {host.id: host for host in modified_hosts if host.id in hosts_by_id}
            for host in modified_hosts:
                await self.validate_subscription_templates(db, host)
                await self.validate_ds_host(db, host, host.id, hosts_by_id=final_hosts)
            # Updating a download host must not introduce a chain for an unchanged parent.
            for host in db_hosts:
                if host.id not in modified_ids and self._download_host_id(host) in modified_ids:
                    await self.validate_ds_host(db, host, host.id, hosts_by_id=final_hosts)
            await self.check_host_inbound_tags(list({host.inbound_tag for host in modified_hosts if host.inbound_tag}))
            for host in modified_hosts:
                await self.validate_mtproto_host(db, host)
            await crud_modify_hosts(db, modified_hosts, db_hosts)
        except Exception:
            await db.rollback()
            raise

        db_hosts = await get_hosts(db=db)
        await host_manager.add_hosts(db, db_hosts)

        logger.info(f'Host\'s has been modified by admin "{admin.username}"')

        asyncio.create_task(notification.modify_hosts(admin.username))

        return [HostResponse.from_stored(host) for host in db_hosts]

    async def bulk_remove_hosts(
        self, db: AsyncSession, bulk_hosts: BulkHostSelection, admin: AdminDetails
    ) -> RemoveHostsResponse:
        """Remove multiple hosts by ID"""
        ids_list = list(bulk_hosts.ids)
        if not ids_list:
            await self.raise_error(message="Host selection cannot be empty", code=400)
        db_hosts = await get_hosts(db, HostListQuery(ids=ids_list, limit=len(ids_list)))

        found_ids = {h.id for h in db_hosts}
        missing = set(ids_list) - found_ids
        if missing:
            await self.raise_error(message="Host not found", code=404)

        host_ids = [h.id for h in db_hosts]
        await self.check_download_hosts_unused(db, set(host_ids))

        # Batch delete using CRUD function
        await remove_hosts(db, host_ids)

        # Update host manager and notify
        for db_host in db_hosts:
            logger.info(f'Host "{db_host.id}" deleted by admin "{admin.username}"')
            host = HostResponse.from_stored(db_host)
            asyncio.create_task(notification.remove_host(host, admin.username))
            await host_manager.remove_host(host.id)

        return RemoveHostsResponse(hosts=[str(h.id) for h in db_hosts], count=len(db_hosts))

    @staticmethod
    def _build_bulk_action_response(hosts: list[ProxyHost]) -> BulkHostsActionResponse:
        host_ids = [str(host.id) for host in hosts if host.id is not None]
        return BulkHostsActionResponse(hosts=host_ids, count=len(host_ids))

    async def bulk_set_hosts_disabled(
        self,
        db: AsyncSession,
        bulk_hosts: BulkHostSelection,
        admin: AdminDetails,
        *,
        is_disabled: bool,
    ) -> BulkHostsActionResponse:
        """Change the enabled state of an explicitly selected, nonempty set of hosts."""
        ids_list = list(bulk_hosts.ids)
        if not ids_list:
            await self.raise_error(message="Host selection cannot be empty", code=400)
        db_hosts = await get_hosts(db, HostListQuery(ids=ids_list, limit=len(ids_list)))

        found_ids = {h.id for h in db_hosts}
        missing = set(ids_list) - found_ids
        if missing:
            await self.raise_error(message="Host not found", code=404)

        hosts_to_update = [db_host for db_host in db_hosts if db_host.is_disabled != is_disabled]

        for db_host in hosts_to_update:
            db_host.is_disabled = is_disabled

        await db.commit()

        for db_host in hosts_to_update:
            await db.refresh(db_host)

        # All of them, not only the changed ones: a request that failed after its commit is repaired by trying again.
        # Hosts that use a toggled host as their download host embed it, so rebuild them too.
        dependents = self._dependent_hosts(await get_hosts(db=db), found_ids)
        await host_manager.add_hosts(db, [*db_hosts, *dependents])

        for db_host in hosts_to_update:
            host = HostResponse.from_stored(db_host)
            asyncio.create_task(notification.modify_host(host, admin.username))
            logger.info(
                f'Host "{db_host.id}" bulk {"disabled" if is_disabled else "enabled"} by admin "{admin.username}"'
            )

        return self._build_bulk_action_response(hosts_to_update)
