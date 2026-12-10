"""Tests for ConnectionPool, PoolConfig, and PooledConnection."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shuttle.core.connection_pool import ConnectionPool, PoolConfig, PooledConnection
from shuttle.core.proxy import NodeConnectInfo

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_info(node_id: str = "test-node") -> NodeConnectInfo:
    return NodeConnectInfo(
        node_id=node_id,
        hostname="localhost",
        username="testuser",
    )


def make_mock_conn(*, closing: bool = False) -> MagicMock:
    """Return a mock asyncssh connection."""
    conn = MagicMock()
    conn.is_closed.return_value = closing
    conn.close = MagicMock()
    return conn


def make_pooled(
    node_id: str = "test-node", *, closing: bool = False
) -> PooledConnection:
    return PooledConnection(conn=make_mock_conn(closing=closing), node_id=node_id)


# ---------------------------------------------------------------------------
# PoolConfig defaults
# ---------------------------------------------------------------------------


def test_pool_config_defaults():
    cfg = PoolConfig()
    assert cfg.max_per_node == 5
    assert cfg.max_total == 50
    assert cfg.idle_timeout == 300.0
    assert cfg.max_lifetime == 3600.0


def test_pool_config_custom():
    cfg = PoolConfig(
        max_per_node=2, max_total=10, idle_timeout=60.0, max_lifetime=600.0
    )
    assert cfg.max_per_node == 2
    assert cfg.max_total == 10
    assert cfg.idle_timeout == 60.0
    assert cfg.max_lifetime == 600.0


# ---------------------------------------------------------------------------
# PooledConnection expiry
# ---------------------------------------------------------------------------


def test_pooled_connection_not_expired_fresh():
    pc = make_pooled()
    assert not pc.is_expired(idle_timeout=300.0, max_lifetime=3600.0)


def test_pooled_connection_expired_idle(monkeypatch):
    pc = make_pooled()
    # Simulate time passing beyond idle_timeout
    monkeypatch.setattr(time, "monotonic", lambda: pc.last_used_at + 301)
    assert pc.is_expired(idle_timeout=300.0, max_lifetime=3600.0)


def test_pooled_connection_expired_lifetime(monkeypatch):
    pc = make_pooled()
    # Simulate time passing beyond max_lifetime
    monkeypatch.setattr(time, "monotonic", lambda: pc.created_at + 3601)
    assert pc.is_expired(idle_timeout=300.0, max_lifetime=3600.0)


def test_pooled_connection_touch_updates_last_used():
    pc = make_pooled()
    original = pc.last_used_at
    # Small sleep to ensure time advances
    time.sleep(0.01)
    pc.touch()
    assert pc.last_used_at >= original


# ---------------------------------------------------------------------------
# acquire / release / reuse
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_acquire_creates_new_connection():
    pool = ConnectionPool(PoolConfig(max_per_node=2))
    info = make_info()
    pool.register_node(info)

    mock_conn = make_mock_conn()

    with patch(
        "shuttle.core.connection_pool.connect_ssh",
        new_callable=AsyncMock,
        return_value=mock_conn,
    ):
        pc = await pool.acquire("test-node")

    assert pc.node_id == "test-node"
    assert pc.conn is mock_conn
    assert pool._active["test-node"] == 1


@pytest.mark.asyncio
async def test_release_puts_connection_in_idle():
    pool = ConnectionPool(PoolConfig(max_per_node=2))
    info = make_info()
    pool.register_node(info)

    mock_conn = make_mock_conn()

    with patch(
        "shuttle.core.connection_pool.connect_ssh",
        new_callable=AsyncMock,
        return_value=mock_conn,
    ):
        pc = await pool.acquire("test-node")

    await pool.release(pc)

    assert pool._active["test-node"] == 0
    assert len(pool._idle["test-node"]) == 1


@pytest.mark.asyncio
async def test_acquire_reuses_idle_connection():
    pool = ConnectionPool(PoolConfig(max_per_node=2))
    info = make_info()
    pool.register_node(info)

    mock_conn = make_mock_conn()

    with patch(
        "shuttle.core.connection_pool.connect_ssh",
        new_callable=AsyncMock,
        return_value=mock_conn,
    ) as mock_create:
        pc1 = await pool.acquire("test-node")
        await pool.release(pc1)

        # Second acquire should reuse the idle connection without creating a new one
        pc2 = await pool.acquire("test-node")

    assert mock_create.call_count == 1  # Only one real connection created
    assert pc2.conn is mock_conn


@pytest.mark.asyncio
async def test_acquire_raises_when_max_per_node_reached():
    pool = ConnectionPool(PoolConfig(max_per_node=1))
    info = make_info()
    pool.register_node(info)

    mock_conn = make_mock_conn()

    with patch(
        "shuttle.core.connection_pool.connect_ssh",
        new_callable=AsyncMock,
        return_value=mock_conn,
    ):
        _pc = await pool.acquire("test-node")

        with pytest.raises(RuntimeError, match="Per-node limit reached"):
            await pool.acquire("test-node")


@pytest.mark.asyncio
async def test_acquire_raises_for_unregistered_node():
    pool = ConnectionPool()
    with pytest.raises(KeyError, match="not registered"):
        await pool.acquire("ghost-node")


# ---------------------------------------------------------------------------
# max_total global limit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_global_limit_enforced():
    pool = ConnectionPool(PoolConfig(max_per_node=5, max_total=1))
    info_a = make_info("node-a")
    info_b = make_info("node-b")
    pool.register_node(info_a)
    pool.register_node(info_b)

    mock_conn = make_mock_conn()

    with patch(
        "shuttle.core.connection_pool.connect_ssh",
        new_callable=AsyncMock,
        return_value=mock_conn,
    ):
        await pool.acquire("node-a")

        with pytest.raises(RuntimeError, match="Global connection limit"):
            await pool.acquire("node-b")


# ---------------------------------------------------------------------------
# context manager
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connection_context_manager():
    pool = ConnectionPool()
    info = make_info()
    pool.register_node(info)

    mock_conn = make_mock_conn()

    with patch(
        "shuttle.core.connection_pool.connect_ssh",
        new_callable=AsyncMock,
        return_value=mock_conn,
    ):
        async with pool.connection("test-node") as pc:
            assert pc.node_id == "test-node"

    # After context exit the connection should be in the idle pool
    assert pool._active["test-node"] == 0


@pytest.mark.asyncio
async def test_connection_context_manager_releases_on_error():
    pool = ConnectionPool()
    info = make_info()
    pool.register_node(info)

    mock_conn = make_mock_conn()

    with patch(
        "shuttle.core.connection_pool.connect_ssh",
        new_callable=AsyncMock,
        return_value=mock_conn,
    ):
        with pytest.raises(ValueError):
            async with pool.connection("test-node"):
                raise ValueError("boom")

    assert pool._active["test-node"] == 0


# ---------------------------------------------------------------------------
# close_all
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_close_all_closes_idle_connections():
    pool = ConnectionPool()
    info = make_info()
    pool.register_node(info)

    mock_conn = make_mock_conn()

    with patch(
        "shuttle.core.connection_pool.connect_ssh",
        new_callable=AsyncMock,
        return_value=mock_conn,
    ):
        pc = await pool.acquire("test-node")
        await pool.release(pc)

    assert len(pool._idle["test-node"]) == 1

    await pool.close_all()

    assert "test-node" not in pool._idle or len(pool._idle["test-node"]) == 0
    mock_conn.close.assert_called()


# ---------------------------------------------------------------------------
# evict_expired
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_evict_expired_removes_old_connections(monkeypatch):
    pool = ConnectionPool(PoolConfig(idle_timeout=10.0, max_lifetime=3600.0))
    info = make_info()
    pool.register_node(info)

    mock_conn = make_mock_conn()

    with patch(
        "shuttle.core.connection_pool.connect_ssh",
        new_callable=AsyncMock,
        return_value=mock_conn,
    ):
        pc = await pool.acquire("test-node")
        await pool.release(pc)

    assert len(pool._idle["test-node"]) == 1

    # Fast-forward time so the connection is idle-expired
    monkeypatch.setattr(time, "monotonic", lambda: pc.last_used_at + 11)

    evicted = await pool.evict_expired()
    assert evicted == 1
    assert len(pool._idle["test-node"]) == 0


@pytest.mark.asyncio
async def test_evict_expired_keeps_fresh_connections():
    pool = ConnectionPool(PoolConfig(idle_timeout=300.0))
    info = make_info()
    pool.register_node(info)

    mock_conn = make_mock_conn()

    with patch(
        "shuttle.core.connection_pool.connect_ssh",
        new_callable=AsyncMock,
        return_value=mock_conn,
    ):
        pc = await pool.acquire("test-node")
        await pool.release(pc)

    evicted = await pool.evict_expired()
    assert evicted == 0
    assert len(pool._idle["test-node"]) == 1


@pytest.mark.asyncio
async def test_unregister_node_removes_registry_entry():
    pool = ConnectionPool()
    pool.register_node(make_info("n1"))
    pool.unregister_node("n1")
    assert "n1" not in pool._registry


@pytest.mark.asyncio
async def test_acquire_skips_closed_idle_connection():
    pool = ConnectionPool(PoolConfig(max_per_node=2))
    pool.register_node(make_info())
    dead = make_mock_conn(closing=True)
    alive = make_mock_conn()

    with patch(
        "shuttle.core.connection_pool.connect_ssh",
        new_callable=AsyncMock,
        return_value=alive,
    ) as mock_ssh:
        pc1 = await pool.acquire("test-node")
        await pool.release(pc1)
        pool._idle["test-node"][0].conn = dead

        pc2 = await pool.acquire("test-node")

    assert pc2.conn is alive
    assert mock_ssh.await_count >= 1


@pytest.mark.asyncio
async def test_acquire_connection_failure_unreserves_slots():
    pool = ConnectionPool(PoolConfig(max_per_node=2))
    pool.register_node(make_info())

    with patch(
        "shuttle.core.connection_pool.connect_ssh",
        new_callable=AsyncMock,
        side_effect=OSError("boom"),
    ):
        with pytest.raises(OSError, match="boom"):
            await pool.acquire("test-node")

    assert pool._active["test-node"] == 0
    assert pool._global_active == 0


@pytest.mark.asyncio
async def test_release_unknown_node_id_closes_connection():
    """When per-node lock map has no entry, release closes the connection only."""
    pool = ConnectionPool()
    pc = make_pooled(node_id="never-registered")
    await pool.release(pc)
    pc.conn.close.assert_called_once()


@pytest.mark.asyncio
async def test_release_expired_connection_closes_and_decrements_global(monkeypatch):
    pool = ConnectionPool(PoolConfig(idle_timeout=1.0, max_lifetime=3600.0))
    pool.register_node(make_info())
    mock_conn = make_mock_conn()
    with patch(
        "shuttle.core.connection_pool.connect_ssh",
        new_callable=AsyncMock,
        return_value=mock_conn,
    ):
        pc = await pool.acquire("test-node")

    monkeypatch.setattr(time, "monotonic", lambda: pc.last_used_at + 10)
    await pool.release(pc)

    mock_conn.close.assert_called()
    assert pool._global_active == 0


@pytest.mark.asyncio
async def test_evict_expired_counts_closed_idle():
    pool = ConnectionPool()
    pool.register_node(make_info())
    pc = make_pooled(closing=True)
    pool._idle["test-node"].append(pc)
    pool._global_active = 1
    n = await pool.evict_expired()
    assert n == 1


@pytest.mark.asyncio
async def test_start_eviction_loop_runs_one_tick():
    pool = ConnectionPool()
    pool.register_node(make_info())
    real_sleep = asyncio.sleep

    async def short_sleep(_delay: float) -> None:
        await real_sleep(0.01)

    with patch("shuttle.core.connection_pool.asyncio.sleep", side_effect=short_sleep):
        await pool.start_eviction_loop(interval=0.01)
        await real_sleep(0.05)

    assert pool._eviction_task is not None
    await pool.close_all()
    assert pool._eviction_task is None


@pytest.mark.asyncio
async def test_close_node_clears_idle_and_registry():
    pool = ConnectionPool()
    pool.register_node(make_info())
    mock_conn = make_mock_conn()
    with patch(
        "shuttle.core.connection_pool.connect_ssh",
        new_callable=AsyncMock,
        return_value=mock_conn,
    ):
        pc = await pool.acquire("test-node")
        await pool.release(pc)
    await pool.close_node("test-node")
    assert "test-node" not in pool._registry


# ---------------------------------------------------------------------------
# Dynamic node hot-reload (node_loader / refresh_node / sync_node)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_acquire_hot_loads_new_node_via_loader():
    """A node added to the backing store after startup is registered on demand."""
    store: dict[str, NodeConnectInfo] = {}

    async def loader(name: str) -> NodeConnectInfo | None:
        return store.get(name)

    pool = ConnectionPool(node_loader=loader)
    # Initially absent
    with pytest.raises(KeyError):
        await pool.acquire("new-node")

    # Externally added later
    store["new-node"] = NodeConnectInfo(
        node_id="new-node", hostname="10.0.0.99", username="testuser"
    )
    mock_conn = make_mock_conn()
    with patch(
        "shuttle.core.connection_pool.connect_ssh",
        new_callable=AsyncMock,
        return_value=mock_conn,
    ) as mock_ssh:
        async with pool.connection("new-node") as pc:
            assert pc.conn is mock_conn

    mock_ssh.assert_awaited_once()
    assert mock_ssh.call_args.args[0].hostname == "10.0.0.99"
    assert "new-node" in pool._registry


@pytest.mark.asyncio
async def test_acquire_reuses_idle_when_loader_config_unchanged():
    """When loader returns identical NodeConnectInfo, warm idle connections are reused."""
    info = NodeConnectInfo(node_id="node-a", hostname="10.0.0.1", username="testuser")

    async def loader(name: str) -> NodeConnectInfo | None:
        return info if name == "node-a" else None

    pool = ConnectionPool(node_loader=loader)
    mock_conn = make_mock_conn()
    with patch(
        "shuttle.core.connection_pool.connect_ssh",
        new_callable=AsyncMock,
        return_value=mock_conn,
    ) as mock_ssh:
        async with pool.connection("node-a") as pc1:
            pass
        async with pool.connection("node-a") as pc2:
            assert pc2.conn is pc1.conn

    mock_ssh.assert_awaited_once()


@pytest.mark.asyncio
async def test_acquire_evicts_idle_and_reconnects_when_loader_config_changed():
    """Editing a node's host/credentials evicts idle connections and reconnects."""
    store = {
        "node-a": NodeConnectInfo(
            node_id="node-a", hostname="10.0.0.1", username="testuser", password="old"
        )
    }

    async def loader(name: str) -> NodeConnectInfo | None:
        return store.get(name)

    pool = ConnectionPool(node_loader=loader)
    conn1 = make_mock_conn()
    conn2 = make_mock_conn()

    with patch(
        "shuttle.core.connection_pool.connect_ssh",
        new_callable=AsyncMock,
        side_effect=[conn1, conn2],
    ) as mock_ssh:
        async with pool.connection("node-a") as pc1:
            assert pc1.conn is conn1

        # Simulate external node edit (new password & host)
        store["node-a"] = NodeConnectInfo(
            node_id="node-a", hostname="10.0.0.2", username="testuser", password="new"
        )

        async with pool.connection("node-a") as pc2:
            assert pc2.conn is conn2

    conn1.close.assert_called_once()
    assert mock_ssh.await_count == 2
    assert mock_ssh.call_args_list[1].args[0].hostname == "10.0.0.2"
    assert mock_ssh.call_args_list[1].args[0].password == "new"


@pytest.mark.asyncio
async def test_release_discards_inflight_connection_from_superseded_config():
    """An active connection checked out before a config change must not re-enter idle pool."""
    pool = ConnectionPool()
    pool.register_node(
        NodeConnectInfo(
            node_id="node-a", hostname="localhost", username="testuser", password="old"
        )
    )

    conn1 = make_mock_conn()
    with patch(
        "shuttle.core.connection_pool.connect_ssh",
        new_callable=AsyncMock,
        return_value=conn1,
    ):
        pc = await pool.acquire("node-a")

    changed = await pool.refresh_node(
        NodeConnectInfo(
            node_id="node-a", hostname="localhost", username="testuser", password="new"
        )
    )
    assert changed is True

    await pool.release(pc)
    conn1.close.assert_called_once()
    assert len(pool._idle["node-a"]) == 0
    assert pool._global_active == 0


@pytest.mark.asyncio
async def test_acquire_evicts_and_raises_when_node_deleted_from_loader():
    """Deleting a node in the backing store closes idle connections and raises KeyError."""
    store: dict[str, NodeConnectInfo] = {"node-a": make_info("node-a")}

    async def loader(name: str) -> NodeConnectInfo | None:
        return store.get(name)

    pool = ConnectionPool(node_loader=loader)
    conn1 = make_mock_conn()
    with patch(
        "shuttle.core.connection_pool.connect_ssh",
        new_callable=AsyncMock,
        return_value=conn1,
    ):
        async with pool.connection("node-a"):
            pass

    del store["node-a"]

    with pytest.raises(KeyError):
        await pool.acquire("node-a")

    conn1.close.assert_called_once()
    assert "node-a" not in pool._registry
    assert pool._global_active == 0
