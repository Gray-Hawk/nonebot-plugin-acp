"""Stateless Streamable HTTP per-request Bearer isolation on the NB MCP endpoint."""
import asyncio
from contextlib import asynccontextmanager
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from tests import _bootstrap  # noqa: F401
from nonebot_plugin_acp.core.active_session import ActiveSessionManager
from nonebot_plugin_acp.core.bot_registry import BotRegistry
from nonebot_plugin_acp.core.message_buffer import MessageBuffer
from nonebot_plugin_acp.core.session import ACP_MCP_TOKEN_PREFIX, session_manager
from nonebot_plugin_acp.core.storage.image_cache import ImageCache
from nonebot_plugin_acp.core.storage.message_store import MessageStore
from nonebot_plugin_acp.mcp.server import build_mcp_app


class McpSessionBindingTests(unittest.IsolatedAsyncioTestCase):
    async def test_stateless_transport_isolates_requests_by_bearer_credential(self):
        version = '2025-11-25'
        route = ('onebotv11', False, '48242', '48207')
        key = session_manager.get_session_key(*route)
        other_route = ('milky', False, '48242', '48208')
        credentials = [
            session_manager.issue_acp_mcp(key, route, 0, '48299'),
            session_manager.issue_acp_mcp(session_manager.get_session_key(*other_route), other_route, 0, '48299'),
        ]
        for number, credential in enumerate(credentials):
            credential.session_id = f'test-peer-{number}'
            self.addCleanup(session_manager.revoke_acp_mcp, credential)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = MessageStore(root / 'messages.sqlite')
            self.addCleanup(store.close)
            app = build_mcp_app(
                message_buffer=MessageBuffer(store=store, fetcher=None),
                active_sessions=ActiveSessionManager(),
                bot_registry=BotRegistry(),
                message_store=store,
                image_cache=ImageCache(root / 'images', 1024),
            )

            @asynccontextmanager
            async def lifespan():
                inbound, outbound = asyncio.Queue(), asyncio.Queue()
                task = asyncio.create_task(
                    app({'type': 'lifespan', 'asgi': {'version': '3.0'}, 'state': {}}, inbound.get, outbound.put)
                )
                await inbound.put({'type': 'lifespan.startup'})
                self.assertEqual((await asyncio.wait_for(outbound.get(), 3))['type'], 'lifespan.startup.complete')
                try:
                    yield
                finally:
                    await inbound.put({'type': 'lifespan.shutdown'})
                    self.assertEqual((await asyncio.wait_for(outbound.get(), 3))['type'], 'lifespan.shutdown.complete')
                    await task

            async with lifespan(), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1'
            ) as client:
                async def send(token, method, params=None, *, mcp_id=None, rpc_id=1):
                    headers = {'MCP-Protocol-Version': version, 'Accept': 'application/json, text/event-stream'}
                    if token is not None:
                        headers['Authorization'] = f'Bearer {token}'
                    if mcp_id is not None:
                        headers['Mcp-Session-Id'] = mcp_id
                    frame = {'jsonrpc': '2.0', 'method': method}
                    if rpc_id is not None:
                        frame['id'] = rpc_id
                    if params is not None:
                        frame['params'] = params
                    return await client.post('/mcp', headers=headers, json=frame)

                for credential in credentials:
                    response = await send(
                        credential.token,
                        'initialize',
                        {
                            'protocolVersion': version,
                            'capabilities': {},
                            'clientInfo': {'name': 'fixture', 'version': '1'},
                        },
                    )
                    self.assertEqual(response.status_code, 200)
                    # Stateless HTTP must never issue a stateful Mcp-Session-Id header.
                    self.assertNotIn('mcp-session-id', {k.lower() for k in response.headers})
                    notif = await send(credential.token, 'notifications/initialized', rpc_id=None)
                    self.assertEqual(notif.status_code, 202)

                # Each valid credential works independently with no Mcp-Session-Id.
                for credential in credentials:
                    own = await send(credential.token, 'tools/list')
                    self.assertEqual(own.status_code, 200)
                    self.assertIn('send_file', own.text)
                    self.assertNotIn('push_message', own.text)

                # Cross-session tool isolation is enforced per-request by Bearer credential.
                cross_0_to_1 = await send(
                    credentials[0].token,
                    'tools/call',
                    {'name': 'get_recent_messages', 'arguments': {'adapter': 'milky', 'group_id': '48208'}},
                )
                self.assertEqual(cross_0_to_1.status_code, 200)
                self.assertIn('not authorized', cross_0_to_1.text)

                own_0 = await send(
                    credentials[0].token,
                    'tools/call',
                    {'name': 'get_recent_messages', 'arguments': {'adapter': 'onebotv11', 'group_id': '48207'}},
                )
                self.assertEqual(own_0.status_code, 200)
                self.assertNotIn('not authorized', own_0.text)

                cross_1_to_0 = await send(
                    credentials[1].token,
                    'tools/call',
                    {'name': 'get_recent_messages', 'arguments': {'adapter': 'onebotv11', 'group_id': '48207'}},
                )
                self.assertEqual(cross_1_to_0.status_code, 200)
                self.assertIn('not authorized', cross_1_to_0.text)

                # Wrong/unknown ACP Bearer token is rejected with 401.
                bogus = await send(f'{ACP_MCP_TOKEN_PREFIX}nonexistent_token_value', 'tools/list')
                self.assertEqual(bogus.status_code, 401)

                # Closing credential is rejected on normal requests with 401.
                session_manager.clear_session(*route)
                credentials[0].closing = True
                blocked = await send(credentials[0].token, 'tools/list')
                self.assertEqual(blocked.status_code, 401)

                # Legacy DELETE with Mcp-Session-Id is handled cleanly without crashing.
                del_headers = {
                    'MCP-Protocol-Version': version,
                    'Authorization': f'Bearer {credentials[0].token}',
                    'Mcp-Session-Id': 'legacy-session-id',
                }
                legacy_delete = await client.delete('/mcp', headers=del_headers)
                self.assertIn(legacy_delete.status_code, (200, 405))
                self.assertIsNone(session_manager.resolve_acp_mcp(credentials[0].token))

                # Revoked credential is rejected with 401 for both POST and DELETE.
                session_manager.revoke_acp_mcp(credentials[0])
                expired = await send(credentials[0].token, 'tools/list')
                self.assertEqual(expired.status_code, 401)
                revoked_delete = await client.delete('/mcp', headers=del_headers)
                self.assertEqual(revoked_delete.status_code, 401)

                # Valid other credential remains completely unaffected.
                still_valid = await send(credentials[1].token, 'tools/list')
                self.assertEqual(still_valid.status_code, 200)
                self.assertIn('send_file', still_valid.text)
