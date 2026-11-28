"""Integration checks for the agent protocol and real ACP model/export pipeline."""
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'src' / 'airport_canvas'
sys.path.insert(0, str(SOURCE))
from airport_scene import AirportScene
from acp_cli import apply_operations, CliError
from PIL import Image


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class CliTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='acp_cli_test_')
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.project = self.folder / '机场.ACP'
        AirportScene().save(self.project)

    def cli(self, *args, stdin=None, expected=0):
        completed = subprocess.run(
            [sys.executable, '-B', str(ROOT / 'airport_canvas_cli.py'), *map(str, args)],
            input=stdin, capture_output=True, encoding='utf8', cwd=self.folder, timeout=120)
        self.assertEqual(completed.returncode, expected, completed.stdout + completed.stderr)
        response = json.loads(completed.stdout)
        self.assertEqual(response['ok'], expected in (0, 3), response)
        return response.get('result') if response['ok'] else response['error']

    def apply(self, operations, *args, expected=0):
        return self.cli('apply', self.project, '--operations', '-', *args,
                        stdin=json.dumps(operations, ensure_ascii=False), expected=expected)

    def create_network(self):
        return self.apply([
            {'op': 'create_asset', 'kind': 'RUNWAY', 'name': '09 / 27',
             'points': [[0, 0], [2400, 0]], 'as': 'rwy'},
            {'op': 'create_asset', 'kind': 'TAXIWAY', 'name': 'A 滑行道',
             'points': [[0, 230], [2400, 230]], 'props': {'width': 23}, 'as': 'twy'},
            {'op': 'connect', 'from': {'asset': {'$ref': 'rwy'}, 'station': 200, 'direction': 1},
             'to': {'asset': {'$ref': 'twy'}, 'station': 200, 'direction': 1},
             'role': 'EXIT', 'props': {'geometry': 'STRAIGHT'}, 'as': 'exit'},
        ], '--in-place')['aliases']

    def test_schema_new_and_json_errors(self):
        schema = self.cli('schema')
        self.assertEqual(len(schema['batch_schema']['items']['oneOf']), 13)
        new = self.folder / 'demo.ACP'
        self.cli('new', '-o', new, '--demo')
        self.assertGreater(self.cli('inspect', new)['counts']['assets'], 2)
        self.cli('new', '-o', new, expected=2)
        self.cli('unknown', expected=2)
        self.cli('inspect', self.folder / 'missing.ACP', expected=2)
        self.cli('apply', self.project, '--operations', '-', '--dry-run',
                 stdin='[', expected=2)
        self.cli('apply', self.project, '--operations', '-', '--dry-run',
                 stdin='[{"op":"translate","id":"x","dx":NaN,"dy":0}]', expected=2)

    def test_batch_refs_query_connections_and_route(self):
        ids = self.create_network()
        rows = self.cli('inspect', self.project, '--kind', 'TAXIWAY', '--name', '滑行')['objects']
        self.assertEqual([row['id'] for row in rows], [ids['twy']])
        self.assertEqual(self.cli('inspect', self.project, '--id', ids['twy'])['object']['props']['width'], 23)
        self.assertTrue(self.cli('route', self.project, '--from', ids['rwy'], '--to', ids['twy'])['found'])
        self.apply([{'op': 'update_movement', 'id': ids['exit'], 'props': {'enabled': False}}], '--in-place')
        self.assertFalse(self.cli('route', self.project, '--from', ids['rwy'], '--to', ids['twy'])['found'])

    def test_edit_split_group_marking_and_scenario(self):
        ids = self.create_network()
        result = self.apply([
            {'op': 'create_group', 'name': 'Agent group', 'as': 'group'},
            {'op': 'reparent', 'id': ids['twy'], 'parent': {'$ref': 'group'}},
            {'op': 'update_asset', 'id': ids['twy'], 'name': 'A 已编辑', 'props': {'width': 25}},
            {'op': 'translate', 'id': ids['twy'], 'dx': 10, 'dy': 0},
            {'op': 'split_asset', 'id': ids['twy'], 'station': 1200, 'as': 'second'},
            {'op': 'create_marking', 'mark_type': 'LOCATION', 'name': '位置标志',
             'points': [[300, 230], [310, 230]], 'props': {'text': 'A'}, 'as': 'mark'},
            {'op': 'set_scenario', 'props': {'closed_assets': [{'$ref': 'second'}], 'night': True}},
            {'op': 'update_meta', 'props': {'name': 'Agent airport', 'magnetic_declination': 0}},
            {'op': 'delete', 'id': {'$ref': 'mark'}},
        ], '--in-place')
        scene = AirportScene.load(self.project)
        self.assertEqual(scene.assets[ids['twy']]['name'], 'A 已编辑')
        self.assertEqual(scene.assets[ids['twy']]['props']['width'], 25)
        self.assertEqual(scene.assets[ids['twy']]['container_id'], result['aliases']['group'])
        self.assertEqual(scene.scenario['closed_assets'], [result['aliases']['second']])
        self.assertTrue(scene.scenario['night'])
        self.assertNotIn(result['aliases']['mark'], scene.assets)
        self.assertEqual(scene.data['meta']['name'], 'Agent airport')
        self.assertEqual(len(scene.movements), 2)

    def test_failed_batch_and_dry_run_leave_files_untouched(self):
        ids = self.create_network()
        before = self.project.read_bytes()
        operations = [
            {'op': 'update_asset', 'id': ids['twy'], 'name': 'Must roll back'},
            {'op': 'update_asset', 'id': ids['rwy'], 'props': {'width': -5}},
        ]
        output = self.folder / 'should-not-exist.ACP'
        self.apply(operations, '-o', output, expected=2)
        self.assertEqual(self.project.read_bytes(), before)
        self.assertFalse(output.exists())
        scene = AirportScene.load(self.project)
        original = copy.deepcopy(scene.data)
        with self.assertRaises(ValueError):
            apply_operations(scene, operations)
        self.assertEqual(scene.data, original)
        self.assertEqual(scene.past, [])
        self.apply(operations[:1], '--dry-run')
        self.assertEqual(self.project.read_bytes(), before)
        self.assertEqual(list(self.folder.glob('.*')), [])

    def test_overwrite_requires_explicit_intent(self):
        operations = [{'op': 'update_meta', 'props': {'name': 'copy'}}]
        before = digest(self.project)
        self.apply(operations, '-o', self.project, '--force', expected=2)
        self.cli('export', self.project, '-o', self.project, '--format', 'svg', '--force', expected=2)
        self.cli('audit', self.project, '-o', self.project, '--force', expected=2)
        self.assertEqual(digest(self.project), before)
        output = self.folder / 'copy.ACP'
        self.apply(operations, '-o', output)
        original_output = digest(output)
        self.apply(operations, '-o', output, expected=2)
        self.assertEqual(digest(output), original_output)
        self.assertEqual(digest(self.project), before)

    def test_references_typoes_and_unknown_ids_fail(self):
        for operations in [
            [{'op': 'delete', 'id': 'missing'}],
            [{'op': 'update_meta', 'props': {}, 'typo': True}],
            [{'op': 'create_group', 'name': 'one', 'as': 'x'},
             {'op': 'create_group', 'name': 'two', 'as': 'x'}],
            [{'op': 'reparent', 'id': {'$ref': 'future'}, 'parent': None}],
            [{'op': 'create_asset', 'kind': 'TAXIWAY', 'name': 'bad coordinates',
              'points': [[True, 0], [10, 0]]}],
        ]:
            with self.subTest(operations=operations):
                self.apply(operations, '--in-place', expected=2)
        self.assertEqual(AirportScene.load(self.project).assets, {})

    def test_junction_configuration(self):
        self.apply([
            {'op': 'create_asset', 'kind': 'TAXIWAY', 'name': 'A', 'points': [[-100, 0], [100, 0]]},
            {'op': 'create_asset', 'kind': 'TAXIWAY', 'name': 'B', 'points': [[0, -100], [0, 100]]},
        ], '--in-place')
        junction = self.cli('inspect', self.project, '--junctions')['junctions'][0]
        self.apply([{'op': 'configure_junction', 'id': junction['id'],
                     'settings': {'radius': 30}}], '--in-place')
        self.assertEqual(AirportScene.load(self.project).data['junctions'][junction['id']]['radius'], 30)

    def test_audit_exit_policy_and_export_limits(self):
        ids = self.create_network()
        self.apply([{'op': 'update_asset', 'id': ids['rwy'],
                     'props': {'code_number': 4, 'width': 10}}], '--in-place')
        report_path = self.folder / 'review.json'
        report = self.cli('audit', self.project, '--fail-on', 'FAIL', '-o', report_path, expected=3)
        self.assertEqual(report['report']['status'], 'NOT_CERTIFIED')
        self.assertGreater(report['report']['summary']['FAIL'], 0)
        self.assertEqual(json.loads(report_path.read_text(encoding='utf8')), report['report'])
        output = self.folder / 'large.png'
        self.cli('export', self.project, '-o', output, '--width', '16000', expected=2)
        self.cli('export', self.project, '-o', output, '--box', '0', '0', '0', '1', expected=2)
        self.assertFalse(output.exists())
        output.write_bytes(b'preserve existing output on export failure')
        before = digest(output)
        self.cli('export', self.project, '-o', output, '--width', '16000', '--force', expected=2)
        self.assertEqual(digest(output), before)
        self.assertEqual(list(self.folder.glob('.*')), [])

    def test_small_project_all_export_formats(self):
        self.create_network()
        for kind in ('png', 'svg', 'gif', 'pdf', 'psd', 'pptx'):
            with self.subTest(kind=kind):
                output = self.folder / f'airport.{kind}'
                result = self.cli('export', self.project, '-o', output, '--width', '320')
                self.assertGreater(result['bytes'], 0)
                if kind in ('png', 'gif'):
                    with Image.open(output) as image:
                        self.assertEqual(image.width, 320)
                        image.verify()
                elif kind == 'svg':
                    self.assertEqual(ET.parse(output).getroot().tag, '{http://www.w3.org/2000/svg}svg')
                elif kind == 'pptx':
                    with ZipFile(output) as archive:
                        self.assertIsNone(archive.testzip())
                        self.assertIn('ppt/slides/slide1.xml', archive.namelist())
                else:
                    self.assertTrue(output.read_bytes().startswith(b'%PDF' if kind == 'pdf' else b'8BPS'))

    def test_zsqd_edit_review_and_all_display_mode_exports(self):
        example = SOURCE / 'ZSQD.ACP'
        before = digest(example)
        self.project.write_bytes(example.read_bytes())
        loaded = AirportScene.load(self.project)
        self.assertEqual((len(loaded.assets), len(loaded.movements)), (167, 40))
        taxi = next(a for a in loaded.assets.values() if a['kind'] == 'TAXIWAY')
        output = self.folder / 'ZSQD-edited.ACP'
        self.apply([{'op': 'update_asset', 'id': taxi['id'], 'name': 'Agent 验证滑行道',
                     'props': {'source_note': 'CLI integration test'}}], '-o', output)
        self.assertEqual(AirportScene.load(output).assets[taxi['id']]['name'], 'Agent 验证滑行道')
        report = self.cli('audit', output)['report']
        self.assertEqual(report['summary']['FAIL'], 6)
        for mode in ('MAP', 'F5', 'F6', 'F7', 'F8'):
            for kind in ('png', 'svg'):
                with self.subTest(mode=mode, kind=kind):
                    dest = self.folder / f'ZSQD-{mode}.{kind}'
                    self.cli('export', output, '-o', dest, '--mode', mode, '--width', '600')
                    if kind == 'png':
                        with Image.open(dest) as image:
                            self.assertEqual(image.width, 600)
                            image.verify()
                    else:
                        ET.parse(dest)
        self.assertEqual(digest(example), before)
        self.assertEqual(digest(self.project), before)
        self.assertNotIn('PySide6.QtWidgets', sys.modules)


if __name__ == '__main__':
    unittest.main()
