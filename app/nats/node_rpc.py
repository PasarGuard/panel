import json

import nats.errors

from app.nats.rpc_client import NatsRpcClient
from app.utils.logger import get_logger
from config import nats_settings

logger = get_logger("node-nats")

COMMAND_RECEIPT_TIMEOUT = 5.0


def node_sync_subject() -> str:
    """User syncs have their own subject: one worker answers each, and a worker that does not know it never does."""
    return f"{nats_settings.node_rpc_subject}.sync"


class NodeWorkerUnavailableError(RuntimeError):
    code = 503


def encode_node_command(action: str, payload: dict) -> bytes:
    message = {"action": action, "payload": payload}
    return json.dumps(message, separators=(",", ":")).encode()


class NodeNatsClient(NatsRpcClient):
    def __init__(self):
        super().__init__(nats_settings.node_rpc_subject, nats_settings.node_rpc_timeout, error_message="Node RPC error")

    async def publish(self, action: str, payload: dict):
        client = await self._get_client()
        if not client:
            return
        try:
            await client.publish(nats_settings.node_command_subject, encode_node_command(action, payload))
        except Exception as exc:
            logger.warning(f"Failed to publish node command: {exc}")

    async def send(self, action: str, payload: dict):
        """Publish a command and fail when no node worker received it.

        Only the receipt is confirmed. The command runs in the background, its result shows in the node status.
        """
        client = await self._get_client()
        if not client:
            raise NodeWorkerUnavailableError("NATS is not available, the command was not sent")
        try:
            await client.request(
                nats_settings.node_command_subject, encode_node_command(action, payload), COMMAND_RECEIPT_TIMEOUT
            )
        except nats.errors.NoRespondersError as exc:
            raise NodeWorkerUnavailableError("No node worker is running, the nodes were not restarted") from exc
        except TimeoutError:
            # Not an error: a worker is subscribed, but busy or of a version without receipts. It most likely has the
            # command, and an admin who tries a "failed" restart again would drop every connection twice.
            logger.warning(f"Node worker did not confirm the command {action}")
        except nats.errors.Error as exc:
            raise NodeWorkerUnavailableError(f"The command was not sent to the node worker: {exc!r}") from exc


node_nats_client = NodeNatsClient()
