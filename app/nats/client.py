import nats
from nats.js.client import JetStreamContext
from nats.js.kv import KeyValue

from . import get_nats_config, is_nats_enabled


async def create_nats_client() -> nats.NATS | None:
    """Create a new NATS connection."""
    if not is_nats_enabled():
        return None
    cfg = get_nats_config()
    return await nats.connect(cfg["url"])


async def get_jetstream_context(nc: nats.NATS) -> JetStreamContext:
    """Get JetStream context from NATS connection. JetStream is always enabled."""
    return nc.jetstream()


async def get_or_create_kv_bucket(
    js: JetStreamContext, bucket_name: str, *, ttl: float | None = None
) -> KeyValue | None:
    """Get or create a JetStream KV bucket, requiring the supplied TTL in seconds if set."""
    try:
        if ttl is None:
            return await js.create_key_value(bucket=bucket_name)
        kv = await js.create_key_value(bucket=bucket_name, ttl=ttl)
    except Exception:
        # Bucket already exists
        kv = await js.key_value(bucket=bucket_name)

    if ttl is not None:
        actual_ttl = (await kv.status()).ttl
        if actual_ttl != ttl:
            raise ValueError(
                f"JetStream KV bucket {bucket_name!r} has incompatible TTL ({actual_ttl!r} seconds, expected {ttl} seconds)"
            )
    return kv


async def setup_nats_kv(bucket_name: str) -> tuple[nats.NATS | None, JetStreamContext | None, KeyValue | None]:
    """
    Set up NATS client, JetStream context, and KV bucket in one call.
    Returns (nc, js, kv) tuple. All will be None if NATS is not enabled.
    """
    if not is_nats_enabled():
        return None, None, None

    nc = await create_nats_client()
    if not nc:
        return None, None, None

    js = await get_jetstream_context(nc)
    kv = await get_or_create_kv_bucket(js, bucket_name)

    return nc, js, kv
