"""Tests for shuttle.mcp.server — create_mcp_server integration test."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shuttle.mcp.server import create_mcp_server

EXPECTED_TOOLS = {
    "ssh_run",
    "ssh_list_nodes",
    "ssh_upload",
    "ssh_download",
    "ssh_add_node",
}


@pytest.mark.asyncio
async def test_create_mcp_server_registers_expected_tools(tmp_path):
    """create_mcp_server returns a FastMCP with all 5 Shuttle tools registered."""
    shuttle_dir = tmp_path / ".shuttle"
    shuttle_dir.mkdir()
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"

    # Mock ConnectionPool to avoid SSH connections and eviction loop
    with (
        patch("shuttle.mcp.server.ConnectionPool") as MockPool,
        patch("shuttle.mcp.server.SessionManager") as MockSessionMgr,
    ):
        mock_pool = MagicMock()
        mock_pool._registry = {}
        mock_pool.start_eviction_loop = AsyncMock()
        mock_pool.register_node = MagicMock()
        MockPool.return_value = mock_pool

        mock_session_mgr = MagicMock()
        mock_session_mgr.list_active.return_value = []
        MockSessionMgr.return_value = mock_session_mgr

        mcp = await create_mcp_server(shuttle_dir=shuttle_dir, db_url=db_url)

    # Verify it's a FastMCP
    from fastmcp import FastMCP

    assert isinstance(mcp, FastMCP)

    # Verify all expected tools are registered
    tools = await mcp.get_tools()
    tool_names = set(tools.keys())
    assert EXPECTED_TOOLS.issubset(tool_names), (
        f"Missing tools: {EXPECTED_TOOLS - tool_names}"
    )


@pytest.mark.asyncio
async def test_mcp_server_hot_reloads_nodes_added_edited_deleted_in_db(tmp_path):
    """Nodes added, edited, or deleted in SQLite after server startup work without restart."""
    from types import SimpleNamespace

    from fastmcp import Client

    from shuttle.core.credentials import CredentialManager
    from shuttle.db.engine import create_db_engine, create_session_factory
    from shuttle.db.repository import NodeRepo

    shuttle_dir = tmp_path / ".shuttle"
    shuttle_dir.mkdir()
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'hot_reload.db'}"

    # Start MCP server with ZERO nodes in DB
    mcp = await create_mcp_server(shuttle_dir=shuttle_dir, db_url=db_url)

    # Simulate another process (e.g. `shuttle node add`) writing to the same DB
    ext_engine = create_db_engine(db_url)
    ext_sf = create_session_factory(ext_engine)
    cred_mgr = CredentialManager(shuttle_dir)

    async with ext_sf() as sess:
        repo = NodeRepo(sess)
        node = await repo.create(
            name="hot-node",
            host="10.0.0.10",
            port=22,
            username="alice",
            auth_type="password",
            encrypted_credential=cred_mgr.encrypt("secret1"),
        )

    def _make_fake_conn(label: str):
        conn = MagicMock()
        conn.is_closed.return_value = False
        conn.close = MagicMock()

        async def _run(cmd: str, timeout: float = 30.0, check: bool = False):
            if cmd == "pwd":
                return SimpleNamespace(stdout="/home/alice\n", stderr="", exit_status=0)
            return SimpleNamespace(
                stdout=f"{label}\n---SHUTTLE_PWD---\n/home/alice\n",
                stderr="",
                exit_status=0,
            )

        conn.run = AsyncMock(side_effect=_run)
        return conn

    connect_calls = []

    async def _fake_connect(info):
        connect_calls.append(info)
        return _make_fake_conn(f"{info.hostname}:{info.password}")

    with patch("shuttle.core.connection_pool.connect_ssh", side_effect=_fake_connect):
        async with Client(mcp) as client:
            # 1. Hot-add: immediately usable without restarting MCP server
            res1 = await client.call_tool(
                "ssh_run", {"command": "whoami", "node": "hot-node"}
            )
            assert "10.0.0.10:secret1" in res1.content[0].text
            assert len(connect_calls) == 1

            # 2. Hot-edit: update host & password externally
            async with ext_sf() as sess:
                repo = NodeRepo(sess)
                await repo.update(
                    node.id,
                    host="10.0.0.20",
                    encrypted_credential=cred_mgr.encrypt("secret2"),
                )

            res2 = await client.call_tool(
                "ssh_run", {"command": "whoami", "node": "hot-node"}
            )
            assert "10.0.0.20:secret2" in res2.content[0].text
            assert len(connect_calls) == 2

            # 3. Hot-add with jump host reference
            async with ext_sf() as sess:
                repo = NodeRepo(sess)
                await repo.create(
                    name="target-via-jump",
                    host="192.168.1.50",
                    port=22,
                    username="bob",
                    auth_type="password",
                    encrypted_credential=cred_mgr.encrypt("targetpw"),
                    jump_host_id=node.id,
                )

            res3 = await client.call_tool(
                "ssh_run", {"command": "whoami", "node": "target-via-jump"}
            )
            assert "192.168.1.50:targetpw" in res3.content[0].text
            assert connect_calls[-1].jump_host is not None
            assert connect_calls[-1].jump_host.hostname == "10.0.0.20"

            # 4. Hot-delete: remove node externally
            async with ext_sf() as sess:
                repo = NodeRepo(sess)
                await repo.delete(node.id)

            res4 = await client.call_tool(
                "ssh_run", {"command": "whoami", "node": "hot-node"}
            )
            assert "[ERROR]" in res4.content[0].text

    await ext_engine.dispose()
