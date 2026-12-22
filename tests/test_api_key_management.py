import hashlib

import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.api_keys import create_api_key, delete_api_key, revoke_key, verify_key
from app.core.auth import require_scope, _check_key_rate_limit
from app.database.base import Base
from app.database.models.api_key import ApiKey
from app.database.session import get_postgres_session


@pytest_asyncio.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
        async with session_factory() as session:
            yield session
    finally:
        await engine.dispose()


def build_test_app(session: AsyncSession):
    app = FastAPI()

    async def override_db():
        yield session

    app.dependency_overrides[get_postgres_session] = override_db

    async def override_rate_limit(api_key: ApiKey):
        await _check_key_rate_limit(api_key)
        return api_key

    @app.get("/business")
    async def business_api(api_key: ApiKey = Depends(require_scope("read", "read_write"))):
        return {"ok": True, "scope": api_key.scope}

    @app.get("/admin")
    async def admin_api(api_key: ApiKey = Depends(require_scope("key_admin"))):
        return {"ok": True, "scope": api_key.scope}

    app.dependency_overrides[require_scope("read", "read_write")] = override_rate_limit
    app.dependency_overrides[require_scope("key_admin")] = override_rate_limit
    return app


@pytest.mark.asyncio
async def test_create_api_key_stores_hash_and_metadata(db_session):
    raw_key = await create_api_key(db_session, "integration-test", scope="read_write", rate_limit_per_minute=30)

    assert raw_key
    result = await db_session.execute(select(ApiKey).where(ApiKey.name == "integration-test"))
    key = result.scalar_one()

    assert key.key_hash == hashlib.sha256(raw_key.encode()).hexdigest()
    assert key.scope == "read_write"
    assert key.key_prefix == raw_key[:8]
    assert key.status == "active"
    assert key.is_active is True


@pytest.mark.asyncio
async def test_revoked_key_is_rejected(db_session):
    raw_key = await create_api_key(db_session, "revoke-me", scope="read")

    result = await db_session.execute(select(ApiKey).where(ApiKey.name == "revoke-me"))
    key = result.scalar_one()
    await revoke_key(db_session, key.id)

    authenticated = await verify_key(db_session, raw_key)
    assert authenticated is None


@pytest.mark.asyncio
async def test_admin_cannot_revoke_itself(db_session):
    admin_raw = await create_api_key(db_session, "key-admin", scope="key_admin")
    result = await db_session.execute(select(ApiKey).where(ApiKey.name == "key-admin"))
    admin_key = result.scalar_one()

    with pytest.raises(ValueError, match="cannot revoke itself"):
        await revoke_key(db_session, admin_key.id, acting_key_id=admin_key.id)

    assert await verify_key(db_session, admin_raw) is not None


@pytest.mark.asyncio
async def test_last_active_admin_cannot_be_revoked(db_session):
    await create_api_key(db_session, "key-admin", scope="key_admin")
    result = await db_session.execute(select(ApiKey).where(ApiKey.name == "key-admin"))
    admin_key = result.scalar_one()

    with pytest.raises(ValueError, match="last active key_admin"):
        await revoke_key(db_session, admin_key.id, acting_key_id=999)


@pytest.mark.asyncio
async def test_admin_cannot_revoke_another_admin(db_session):
    await create_api_key(db_session, "admin-one", scope="key_admin")
    await create_api_key(db_session, "admin-two", scope="key_admin")
    result = await db_session.execute(select(ApiKey).where(ApiKey.name == "admin-one"))
    first_admin = result.scalar_one()
    result = await db_session.execute(select(ApiKey).where(ApiKey.name == "admin-two"))
    second_admin = result.scalar_one()

    with pytest.raises(ValueError, match="another key_admin"):
        await revoke_key(db_session, second_admin.id, acting_key_id=first_admin.id)

    assert second_admin.is_active is True


@pytest.mark.asyncio
async def test_admin_cannot_revoke_another_admins_application_key(db_session):
    await create_api_key(db_session, "admin-one", scope="key_admin")
    await create_api_key(db_session, "admin-two", scope="key_admin")
    result = await db_session.execute(select(ApiKey).where(ApiKey.name == "admin-one"))
    first_admin = result.scalar_one()
    result = await db_session.execute(select(ApiKey).where(ApiKey.name == "admin-two"))
    second_admin = result.scalar_one()

    await create_api_key(db_session, "admin-two-reader", scope="read", created_by_id=second_admin.id)
    result = await db_session.execute(select(ApiKey).where(ApiKey.name == "admin-two-reader"))
    second_admin_key = result.scalar_one()

    with pytest.raises(ValueError, match="another admin's created"):
        await revoke_key(db_session, second_admin_key.id, acting_key_id=first_admin.id)

    assert second_admin_key.is_active is True


@pytest.mark.asyncio
async def test_require_scope_blocks_key_admin_on_business_api(db_session):
    app = build_test_app(db_session)
    admin_raw = await create_api_key(db_session, "key-admin", scope="key_admin", rate_limit_per_minute=60)

    client = TestClient(app)
    response = client.get("/business", headers={"X-API-Key": admin_raw})
    assert response.status_code == 403

    read_raw = await create_api_key(db_session, "reader", scope="read", rate_limit_per_minute=60)
    response = client.get("/business", headers={"X-API-Key": read_raw})
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_require_scope_allows_key_admin_for_admin_api(db_session):
    app = build_test_app(db_session)
    admin_raw = await create_api_key(db_session, "key-admin", scope="key_admin", rate_limit_per_minute=60)

    client = TestClient(app)
    response = client.get("/admin", headers={"X-API-Key": admin_raw})
    assert response.status_code == 200
    assert response.json()["scope"] == "key_admin"


@pytest.mark.asyncio
async def test_delete_api_key_removes_record(db_session):
    raw_key = await create_api_key(db_session, "delete-me", scope="write")

    result = await db_session.execute(select(ApiKey).where(ApiKey.name == "delete-me"))
    key = result.scalar_one()
    await delete_api_key(db_session, key.id)

    result = await db_session.execute(select(ApiKey).where(ApiKey.id == key.id))
    assert result.scalar_one_or_none() is None

    assert await verify_key(db_session, raw_key) is None


@pytest.mark.asyncio
async def test_last_active_admin_cannot_be_deleted(db_session):
    await create_api_key(db_session, "key-admin", scope="key_admin")
    result = await db_session.execute(select(ApiKey).where(ApiKey.name == "key-admin"))
    admin_key = result.scalar_one()

    with pytest.raises(ValueError, match="last active key_admin"):
        await delete_api_key(db_session, admin_key.id, acting_key_id=999)


@pytest.mark.asyncio
async def test_admin_cannot_delete_another_admin(db_session):
    await create_api_key(db_session, "admin-one", scope="key_admin")
    await create_api_key(db_session, "admin-two", scope="key_admin")
    result = await db_session.execute(select(ApiKey).where(ApiKey.name == "admin-one"))
    first_admin = result.scalar_one()
    result = await db_session.execute(select(ApiKey).where(ApiKey.name == "admin-two"))
    second_admin = result.scalar_one()

    with pytest.raises(ValueError, match="another key_admin"):
        await delete_api_key(db_session, second_admin.id, acting_key_id=first_admin.id)

    assert await db_session.get(ApiKey, second_admin.id) is not None


@pytest.mark.asyncio
async def test_admin_cannot_delete_another_admins_application_key(db_session):
    await create_api_key(db_session, "admin-one", scope="key_admin")
    await create_api_key(db_session, "admin-two", scope="key_admin")
    result = await db_session.execute(select(ApiKey).where(ApiKey.name == "admin-one"))
    first_admin = result.scalar_one()
    result = await db_session.execute(select(ApiKey).where(ApiKey.name == "admin-two"))
    second_admin = result.scalar_one()

    await create_api_key(db_session, "admin-two-reader", scope="read", created_by_id=second_admin.id)
    result = await db_session.execute(select(ApiKey).where(ApiKey.name == "admin-two-reader"))
    second_admin_key = result.scalar_one()

    with pytest.raises(ValueError, match="another admin's created"):
        await delete_api_key(db_session, second_admin_key.id, acting_key_id=first_admin.id)

    assert await db_session.get(ApiKey, second_admin_key.id) is not None



def twoSum(nums, target):
    hashmap = {}

    for i, num in enumerate(nums):
        complement = target - num

        if complement in hashmap:
            return [hashmap[complement], i]

        hashmap[num] = i

    return []
