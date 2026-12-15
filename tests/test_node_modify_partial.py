import pytest


@pytest.mark.asyncio
async def test_modify_keeps_fields_the_request_left_out(tmp_path):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.db.crud.node import create_node, modify_node
    from app.db.models import Base, CoreConfig
    from app.models.node import NodeCreate, NodeModify

    engine = create_async_engine("sqlite+aiosqlite:///" + str(tmp_path / "modify.db"))
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        db.add(CoreConfig(name="base", config={}))
        await db.commit()
        node = await create_node(
            db,
            NodeCreate(
                name="eu",
                address="203.0.113.10",
                api_port=65000,
                api_key="00010203-0405-0607-0809-0a0b0c0d0e0f",
                core_config_id=1,
                connection_type="grpc",
                keep_alive=60,
            ),
        )
        # NodeModify inherits a non-None api_port default; an unrelated edit must not apply it.
        node = await modify_node(db, node, NodeModify(name="eu-2"))
        assert node.name == "eu-2"
        assert node.api_port == 65000
    await engine.dispose()
