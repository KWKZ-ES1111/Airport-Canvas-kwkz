"""Exercise the real stdio MCP server with the official SDK client."""
import asyncio
from contextlib import asynccontextmanager
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src' / 'airport_canvas'))
from airport_scene import AirportScene
from path_network import build_network, load_network, route_network, validate_network

HAS_MCP = importlib.util.find_spec('mcp') is not None
if HAS_MCP:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client


@unittest.skipUnless(HAS_MCP, 'Install requirements-mcp.txt for MCP protocol tests')
class MCPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='airport_mcp_')
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)

    @asynccontextmanager
    async def session(self):
        parameters = StdioServerParameters(
            command=sys.executable,
            args=['-B', str(ROOT / 'airport_canvas_mcp.py'), '--workspace', str(self.folder)],
            cwd=self.folder, env={'PYTHONUTF8': '1'},
        )
        with (self.folder / 'mcp-stderr.log').open('w', encoding='utf8') as log:
            async with stdio_client(parameters, errlog=log) as streams:
                async with ClientSession(*streams, read_timeout_seconds=60) as session:
                    result = await session.initialize()
                    self.assertEqual(result.server_info.name, 'airport-canvas')
                    yield session

    async def call(self, session, name, args=None, error=False):
        result = await session.call_tool(name, args or {})
        self.assertEqual(result.is_error, error, str(result.content))
        if error:
            return result
        self.assertIsInstance(result.structured_content, dict)
        return result.structured_content

    async def make_network(self, session):
        await self.call(session, 'airport_new', {'output_path': '机场.ACP'})
        result = await self.call(session, 'airport_apply', {
            'path': '机场.ACP', 'in_place': True,
            'operations': [
                {'op': 'create_asset', 'kind': 'RUNWAY', 'name': '09/27',
                 'points': [[0, 0], [2400, 0]], 'as': 'rwy'},
                {'op': 'create_asset', 'kind': 'TAXIWAY', 'name': 'A 滑行道',
                 'points': [[0, 230], [2400, 230]], 'as': 'twy'},
                {'op': 'connect', 'from': {'asset': {'$ref': 'rwy'}, 'station': 200, 'direction': 1},
                 'to': {'asset': {'$ref': 'twy'}, 'station': 200, 'direction': 1},
                 'role': 'EXIT', 'props': {'geometry': 'STRAIGHT'}, 'as': 'exit'},
            ],
        })
        return result['aliases']

    async def test_tools_edit_review_exports_and_apn(self):
        async with self.session() as session:
            tools = (await session.list_tools()).tools
            self.assertEqual(len(tools), 9)
            by_name = {tool.name: tool for tool in tools}
            self.assertTrue(by_name['airport_inspect'].annotations.read_only_hint)
            self.assertFalse(by_name['airport_apply'].annotations.read_only_hint)
            schema = await self.call(session, 'airport_schema')
            self.assertEqual(Path(schema['workspace']), self.folder.resolve())
            ids = await self.make_network(session)
            listed = await self.call(session, 'airport_list_files', {'limit': 1})
            self.assertEqual(listed['pagination']['total'], 1)
            inspected = await self.call(session, 'airport_inspect', {'path': '机场.ACP', 'kind': 'TAXIWAY'})
            self.assertEqual(inspected['objects'][0]['name'], 'A 滑行道')
            original = (self.folder / '机场.ACP').read_bytes()
            operations = [{'op': 'update_asset', 'id': ids['twy'], 'name': '改名'}]
            await self.call(session, 'airport_apply', {'path': '机场.ACP', 'operations': operations, 'dry_run': True})
            self.assertEqual((self.folder / '机场.ACP').read_bytes(), original)
            report = await self.call(session, 'airport_audit', {'path': '机场.ACP', 'statuses': ['UNKNOWN'], 'limit': 1})
            self.assertEqual(len(report['report']['issues']), 1)
            self.assertEqual(report['report']['issues'][0]['status'], 'UNKNOWN')
            for format in ('png', 'svg'):
                exported = await self.call(session, 'airport_export', {
                    'path': '机场.ACP', 'output_path': '图.' + format, 'mode': 'F8', 'width': 600,
                })
                self.assertGreater(exported['bytes'], 0)
                if format == 'svg':
                    ET.parse(exported['output'])
            await self.call(session, 'airport_export_topology', {'path': '机场.ACP', 'output_path': '路网.apn'})
            apn = await self.call(session, 'airport_inspect', {'path': '路网.apn', 'object_id': ids['twy']})
            self.assertEqual(apn['object']['name'], 'A 滑行道')
            args = {'start_asset': ids['rwy'], 'end_asset': ids['twy']}
            acp_route = await self.call(session, 'airport_route', {'path': '机场.ACP', **args})
            apn_route = await self.call(session, 'airport_route', {'path': '路网.apn', **args})
            self.assertTrue(apn_route['found'])
            self.assertAlmostEqual(acp_route['route']['length'], apn_route['route']['length'])
            self.assertGreater(len(apn_route['route']['points']), 2)
            denied = await self.call(session, 'airport_route', {'path': '路网.apn', 'require_permit': True, **args})
            self.assertFalse(denied['found'])
            self.assertEqual((self.folder / '机场.ACP').read_bytes(), original)

    async def test_errors_do_not_kill_server_or_overwrite_files(self):
        async with self.session() as session:
            ids = await self.make_network(session)
            before = (self.folder / '机场.ACP').read_bytes()
            calls = [
                ('airport_inspect', {'path': '../outside.ACP'}),
                ('airport_new', {'output_path': '../outside.ACP'}),
                ('airport_inspect', {'path': 'missing.ACP'}),
                ('airport_inspect', {'path': '机场.ACP', 'limit': 0}),
                ('airport_apply', {'path': '机场.ACP', 'operations': [
                    {'op': 'update_asset', 'id': ids['twy'], 'name': 'roll back'},
                    {'op': 'update_asset', 'id': ids['rwy'], 'props': {'width': -1}},
                ], 'in_place': True}),
                ('airport_apply', {'path': '机场.ACP', 'operations': [{'op': 'delete', 'id': 'missing'}],
                                   'output_path': 'copy.ACP'}),
                ('airport_export', {'path': '机场.ACP', 'output_path': '机场.ACP',
                                    'format': 'svg', 'overwrite': True}),
                ('airport_export_topology', {'path': '机场.ACP', 'output_path': 'wrong.ACP'}),
            ]
            for name, args in calls:
                with self.subTest(tool=name, args=args):
                    await self.call(session, name, args, error=True)
            self.assertEqual((self.folder / '机场.ACP').read_bytes(), before)
            self.assertFalse((self.folder / 'copy.ACP').exists())
            results = await asyncio.gather(*[
                self.call(session, 'airport_inspect', {'path': '机场.ACP', 'object_id': oid})
                for oid in (ids['rwy'], ids['twy'])
            ])
            self.assertEqual(len(results), 2)
            await self.call(session, 'airport_schema')


class PathNetworkTests(unittest.TestCase):
    def test_curved_routes_and_exported_snapshots_match_acp(self):
        scene = AirportScene.demo()
        network = build_network(scene, 'test-source-hash', 'demo.ACP')
        validate_network(network)
        paths = list(network['assets'])
        for first in paths:
            for last in paths:
                reference = scene.route(first, last)
                result = route_network(network, first, last)
                self.assertEqual(reference is None, result is None, (first, last))
                if reference:
                    self.assertAlmostEqual(reference['length'], result['length'], places=7)
        self.assertTrue(any('points' in row for row in network['connections'].values()))
        edge = network['edges'][0]
        edge['length_m'] = -1
        with self.assertRaises(ValueError):
            validate_network(network)

    def test_existing_v6_apn_is_compatible_when_available(self):
        folder = ROOT / 'local-data' / 'airport-ground-chart' / 'v6'
        apn = folder / 'airport-ground-chart-v6-topology.apn'
        if not apn.is_file():
            self.skipTest('Local v6 dataset is not present')
        before = hashlib.sha256(apn.read_bytes()).hexdigest()
        network = load_network(apn)
        scene = AirportScene.load(folder / 'airport-ground-chart-v6.ACP')
        runway = next(aid for aid, a in scene.assets.items() if a['kind'] == 'RUNWAY')
        target = next(aid for aid, a in scene.assets.items() if a['name'] == 'B')
        actual = route_network(network, runway, target)
        self.assertAlmostEqual(scene.route(runway, target)['length'], actual['length'], places=7)
        self.assertEqual(before, hashlib.sha256(apn.read_bytes()).hexdigest())


if __name__ == '__main__':
    unittest.main()
