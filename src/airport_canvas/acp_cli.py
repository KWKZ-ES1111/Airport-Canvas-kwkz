"""Headless, JSON-speaking ACP operations for agents and shell scripts."""
import argparse
from collections import Counter
from contextlib import contextmanager, redirect_stdout
import copy
import json
import math
import os
from pathlib import Path
import sys
import tempfile


class CliError(ValueError):
    """An actionable input or model error."""


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise CliError(message)


STRING = {'type': 'string', 'minLength': 1}
NUMBER = {'type': 'number'}
OBJECT = {'type': 'object'}
REFERENCE = {
    'type': 'object', 'properties': {'$ref': STRING},
    'required': ['$ref'], 'additionalProperties': False,
}
IDENTIFIER = {'oneOf': [STRING, REFERENCE]}
PARENT = {'oneOf': [STRING, REFERENCE, {'type': 'null'}]}
POINTS = {
    'type': 'array', 'minItems': 2, 'maxItems': 5000,
    'items': {'type': 'array', 'items': NUMBER, 'minItems': 2, 'maxItems': 2},
}
PORT = {
    'type': 'object', 'properties': {
        'asset': IDENTIFIER, 'station': NUMBER,
        'direction': {'type': 'integer', 'enum': [-1, 1]},
    }, 'required': ['asset', 'station', 'direction'], 'additionalProperties': False,
}
# These descriptors also drive validation; callers can discover them with `schema`.
OPERATIONS = {
    'create_asset': (
        'Create one asset. For catalog markings prefer create_marking.',
        ['kind', 'name', 'points'],
        {'kind': STRING, 'name': STRING, 'points': POINTS, 'props': OBJECT}, True),
    'update_asset': (
        'Merge props and/or replace name or points using the model callbacks.',
        ['id'], {'id': IDENTIFIER, 'name': STRING, 'points': POINTS, 'props': OBJECT}, False),
    'translate': (
        'Move an asset and its descendants in local metres.',
        ['id', 'dx', 'dy'], {'id': IDENTIFIER, 'dx': NUMBER, 'dy': NUMBER}, False),
    'delete': (
        'Delete an existing asset, connection or group using model cleanup.',
        ['id'], {'id': IDENTIFIER}, False),
    'connect': (
        'Connect two ports; station is metres along an asset, direction is +1/-1.',
        ['from', 'to'], {'from': PORT, 'to': PORT, 'role': STRING,
                         'name': STRING, 'props': OBJECT}, True),
    'update_movement': (
        'Update a connection. Identity cannot be changed.',
        ['id', 'props'], {'id': IDENTIFIER, 'props': OBJECT}, False),
    'create_marking': (
        'Create a marking with catalog defaults; see schema.markings.',
        ['mark_type', 'points'], {'mark_type': STRING, 'points': POINTS,
                                  'name': STRING, 'props': OBJECT}, True),
    'configure_junction': (
        'Configure an existing computed junction; inspect --junctions lists IDs.',
        ['id', 'settings'], {'id': STRING, 'settings': OBJECT}, False),
    'create_group': (
        'Create an organizational group.',
        ['name'], {'name': STRING, 'parent': PARENT}, True),
    'reparent': (
        'Move an object into a group/container, or detach with parent=null.',
        ['id', 'parent'], {'id': IDENTIFIER, 'parent': PARENT}, False),
    'split_asset': (
        'Split a taxi route at a station; result is the new second asset ID.',
        ['id', 'station'], {'id': IDENTIFIER, 'station': NUMBER}, True),
    'set_scenario': (
        'Merge operating scenario fields, e.g. closed_assets or permitted_movements.',
        ['props'], {'props': OBJECT}, False),
    'update_meta': (
        'Merge top-level meta keys. A supplied nested value replaces that whole key.',
        ['props'], {'props': OBJECT}, False),
}
FORMATS = ('png', 'svg', 'gif', 'pdf', 'psd', 'pptx')
MODES = ('MAP', 'F5', 'F6', 'F7', 'F8')
STATUSES = ('PASS', 'FAIL', 'UNKNOWN', 'UNVERIFIED', 'NOT_APPLICABLE', 'REVIEW_REQUIRED')


def operation_schema(name):
    description, required, fields, produces_id = OPERATIONS[name]
    properties = {'op': {'const': name}, **copy.deepcopy(fields)}
    if produces_id:
        properties['as'] = STRING
    return {'type': 'object', 'description': description, 'properties': properties,
            'required': ['op', *required], 'additionalProperties': False}


def validate_value(value, schema, location):
    """Validate the JSON Schema subset used by the operation descriptors."""
    if 'oneOf' in schema:
        for option in schema['oneOf']:
            try:
                validate_value(value, option, location)
                return
            except CliError:
                pass
        raise CliError(f'{location}: value does not match an allowed type')
    kind = schema.get('type')
    valid = {
        'string': isinstance(value, str), 'object': isinstance(value, dict),
        'array': isinstance(value, list), 'null': value is None,
        'number': type(value) in (int, float), 'integer': type(value) is int,
    }
    if kind and not valid[kind]:
        raise CliError(f'{location}: expected {kind}')
    if type(value) in (int, float) and not math.isfinite(value):
        raise CliError(f'{location}: number must be finite')
    if 'const' in schema and value != schema['const']:
        raise CliError(f'{location}: expected {schema["const"]}')
    if 'enum' in schema and value not in schema['enum']:
        raise CliError(f'{location}: expected one of {schema["enum"]}')
    if kind == 'string' and len(value.strip()) < schema.get('minLength', 0):
        raise CliError(f'{location}: string must not be empty')
    if kind == 'array':
        if not schema.get('minItems', 0) <= len(value) <= schema.get('maxItems', math.inf):
            raise CliError(f'{location}: invalid array length')
        for index, item in enumerate(value):
            validate_value(item, schema.get('items', {}), f'{location}[{index}]')
    if kind == 'object':
        fields = schema.get('properties', {})
        missing = set(schema.get('required', [])) - value.keys()
        if missing:
            raise CliError(f'{location}: missing fields {sorted(missing)}')
        if schema.get('additionalProperties') is False and value.keys() - fields.keys():
            raise CliError(f'{location}: unknown fields {sorted(value.keys() - fields.keys())}')
        for key, item in value.items():
            if key in fields:
                validate_value(item, fields[key], f'{location}.{key}')


def reject_constant(value):
    raise CliError(f'Non-finite JSON constant is not allowed: {value}')


def read_json(filename):
    content = sys.stdin.read() if filename == '-' else Path(filename).read_text(encoding='utf-8-sig')
    return json.loads(content, parse_constant=reject_constant)


def resolve_refs(value, aliases):
    if isinstance(value, dict):
        if '$ref' in value:
            if set(value) != {'$ref'} or not isinstance(value['$ref'], str):
                raise CliError('A reference must be exactly {"$ref":"alias"}')
            if value['$ref'] not in aliases:
                raise CliError(f'Unknown or forward reference: {value["$ref"]}')
            return aliases[value['$ref']]
        return {key: resolve_refs(item, aliases) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve_refs(item, aliases) for item in value]
    return value


def objects(scene):
    return {**scene.assets, **scene.movements, **scene.data['groups']}


def require_id(scene, oid, collection=None):
    rows = objects(scene) if collection is None else collection
    if oid not in rows:
        raise CliError(f'Object not found in the requested collection: {oid}')
    return oid


def apply_one(scene, item):
    op = item['op']
    params = {key: value for key, value in item.items() if key not in ('op', 'as')}
    if 'id' in params and op != 'configure_junction':
        collection = (scene.assets if op in ('update_asset', 'translate', 'split_asset') else
                      scene.movements if op == 'update_movement' else None)
        oid = require_id(scene, params.pop('id'), collection)
    if op in ('create_asset', 'create_marking'):
        props = params.pop('props', {})
        if set(props) & set(params):
            raise CliError('props must not duplicate operation parameters')
        return getattr(scene, op)(**params, **props)
    if op == 'update_asset':
        if not params:
            raise CliError('update_asset requires name, points or props')
        scene.update_asset(oid, **params)
    elif op == 'translate':
        scene.translate(oid, **params)
    elif op == 'delete':
        scene.delete(oid)
    elif op == 'connect':
        from_port, to_port = params.pop('from'), params.pop('to')
        require_id(scene, from_port['asset'], scene.assets)
        require_id(scene, to_port['asset'], scene.assets)
        props = params.pop('props', {})
        if set(props) & {'id', 'from', 'to', 'from_port', 'to_port', 'role', 'name'}:
            raise CliError('Connection props must not override identity or port parameters')
        return scene.connect(from_port, to_port, **params, **props)
    elif op == 'update_movement':
        if 'id' in params['props']:
            raise CliError('Connection identity cannot be changed')
        scene.update_movement(oid, **params['props'])
    elif op == 'configure_junction':
        scene.configure_junction(params['id'], **params['settings'])
    elif op == 'create_group':
        return scene.create_group(**params)
    elif op == 'reparent':
        scene.reparent(oid, **params)
    elif op == 'split_asset':
        return scene.split_asset(oid, **params)
    elif op == 'set_scenario':
        scene.set_scenario(**params['props'])
    elif op == 'update_meta':
        scene.data['meta'].update(copy.deepcopy(params['props']))
    return None


def apply_operations(scene, operations):
    if not isinstance(operations, list) or not operations:
        raise CliError('Operations must be a non-empty JSON array')
    # Validate all operation envelopes before performing any edits.
    for index, item in enumerate(operations):
        if not isinstance(item, dict) or item.get('op') not in OPERATIONS:
            raise CliError(f'operations[{index}]: unknown or missing op')
        validate_value(item, operation_schema(item['op']), f'operations[{index}]')
    results, aliases = [], {}
    with scene.transaction('ACP CLI batch'):
        for index, raw in enumerate(operations):
            try:
                alias = raw.get('as')
                if alias in aliases:
                    raise CliError(f'Duplicate alias: {alias}')
                item = resolve_refs(raw, aliases)
                result_id = apply_one(scene, item)
                if alias:
                    aliases[alias] = result_id
                result = {'index': index, 'op': item['op']}
                if result_id is not None:
                    result['id'] = result_id
                results.append(result)
            except (ValueError, KeyError, TypeError, IndexError) as exc:
                raise CliError(f'operations[{index}] ({raw["op"]}): {exc}') from exc
    return {'operations': results, 'aliases': aliases}


def summary(scene):
    return {'meta': scene.data['meta'], 'scenario': scene.scenario,
            'format': scene.data['format'], 'version': scene.data['version'],
            'counts': {'assets': len(scene.assets), 'movements': len(scene.movements),
                       'groups': len(scene.data['groups'])},
            'asset_kinds': dict(sorted(Counter(a['kind'] for a in scene.assets.values()).items()))}


def apply_project(project, operations, output=None, in_place=False, force=False, dry_run=False):
    """Shared CLI/MCP editing entry; operations never pass through protocol stdin."""
    from airport_scene import AirportScene
    source = Path(project).resolve()
    scene = AirportScene.load(source)
    if output and in_place:
        raise CliError('Choose output or in_place, not both')
    if not dry_run and not (output or in_place):
        raise CliError('apply requires --output, --in-place or --dry-run')
    target = check_destination(output or source, source=source, in_place=in_place,
                               force=force or in_place) if (output or in_place) else None
    result = apply_operations(scene, operations)
    if not dry_run:
        with atomic_target(target) as temporary:
            scene.save(temporary)
    return {**result, 'dry_run': dry_run,
            'output': str(target) if target and not dry_run else None, 'summary': summary(scene)}


def same_path(left, right):
    left, right = Path(left), Path(right)
    return left.resolve() == right.resolve() or (
        left.exists() and right.exists() and os.path.samefile(left, right))


def check_destination(output, *, source=None, force=False, in_place=False):
    target = Path(output).resolve()
    if source is not None and same_path(target, source) and not in_place:
        raise CliError('Output matches the input ACP; use apply --in-place explicitly')
    if not target.parent.is_dir():
        raise CliError(f'Output directory does not exist: {target.parent}')
    if target.exists() and not force:
        raise CliError(f'Output already exists: {target}; pass --force to replace it')
    return target


@contextmanager
def atomic_target(target):
    descriptor, name = tempfile.mkstemp(prefix=f'.{target.stem}-', suffix=target.suffix,
                                       dir=target.parent)
    os.close(descriptor)
    temporary = Path(name)
    try:
        yield temporary
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
        temporary.with_name(temporary.name + '.tmp').unlink(missing_ok=True)


def schema_result():
    from airport_scene import KINDS, ROLES
    from marking_catalog import CATALOG
    schemas = [operation_schema(name) for name in OPERATIONS]
    schemas[0]['properties']['kind']['enum'] = sorted(KINDS)
    next(s for s in schemas if s['properties']['op']['const'] == 'connect')[
        'properties']['role']['enum'] = sorted(ROLES)
    return {
        'protocol_version': 1, 'asset_kinds': sorted(KINDS), 'connection_roles': sorted(ROLES),
        'export_formats': FORMATS, 'export_modes': MODES,
        'coordinates': 'Local metres, +x east/right, +y north/up; station is arc length in metres.',
        'reference': 'Use {"$ref":"alias"} to reference an ID produced earlier in this batch.',
        'batch_schema': {'$schema': 'https://json-schema.org/draft/2020-12/schema',
                         'type': 'array', 'minItems': 1, 'items': {'oneOf': schemas}},
        'markings': {key: {'name': row['name'], 'mode': row.get('mode'),
                           'defaults': row.get('defaults', {})} for key, row in CATALOG.items()},
        'exit_codes': {'0': 'Command succeeded (audit findings are data by default)',
                       '1': 'Unexpected internal error', '2': 'Input, dependency or model error',
                       '3': 'Audit matched a --fail-on status'},
    }


def build_parser():
    parser = Parser(description=__doc__)
    parser.add_argument('--pretty', action='store_true', help='Indent the JSON response')
    subs = parser.add_subparsers(dest='command', required=True, parser_class=Parser)
    subs.add_parser('schema', help='Discover operations, marking templates and protocol')
    new = subs.add_parser('new', help='Create an empty or demo ACP')
    new.add_argument('-o', '--output', required=True)
    new.add_argument('--demo', action='store_true')
    new.add_argument('--force', action='store_true')
    inspect = subs.add_parser('inspect', help='Summarize a project or retrieve an object')
    inspect.add_argument('project')
    inspect.add_argument('--id', help='Return a full asset, movement or group')
    inspect.add_argument('--kind', help='Filter asset kind, MOVEMENT or GROUP')
    inspect.add_argument('--name', help='Case-insensitive name substring filter')
    inspect.add_argument('--junctions', action='store_true', help='Include computed junctions')
    edit = subs.add_parser('apply', help='Apply an atomic JSON operation batch')
    edit.add_argument('project')
    edit.add_argument('--operations', required=True, help='JSON file, or - for stdin')
    destination = edit.add_mutually_exclusive_group()
    destination.add_argument('-o', '--output')
    destination.add_argument('--in-place', action='store_true')
    edit.add_argument('--force', action='store_true', help='Allow replacing a separate output')
    edit.add_argument('--dry-run', action='store_true', help='Validate and edit in memory only')
    audit = subs.add_parser('audit', help='Return the full structured review report')
    audit.add_argument('project')
    audit.add_argument('-o', '--output', help='Also write the report as UTF-8 JSON')
    audit.add_argument('--force', action='store_true')
    audit.add_argument('--fail-on', action='append', choices=STATUSES, default=[])
    export = subs.add_parser('export', help='Export an ACP without starting the GUI')
    export.add_argument('project')
    export.add_argument('-o', '--output', required=True)
    export.add_argument('--format', choices=FORMATS, help='Default: infer from output suffix')
    export.add_argument('--mode', choices=MODES, default='MAP')
    export.add_argument('--width', type=int, default=2400, help='Output pixel width')
    export.add_argument('--dpi', type=int, default=150)
    export.add_argument('--box', nargs=4, type=float, metavar=('XMIN', 'YMIN', 'XMAX', 'YMAX'))
    export.add_argument('--transparent', action='store_true')
    export.add_argument('--labels', action='store_true')
    export.add_argument('--no-facilities', action='store_true')
    export.add_argument('--protection', action='store_true')
    export.add_argument('--scale-bar', action='store_true')
    export.add_argument('--force', action='store_true')
    route = subs.add_parser('route', help='Query a directed route between two asset IDs')
    route.add_argument('project')
    route.add_argument('--from', dest='start', required=True)
    route.add_argument('--to', dest='end', required=True)
    route.add_argument('--require-permit', action='store_true')
    return parser


def execute(args):
    from airport_scene import AirportScene, KINDS
    command = args.command
    if command == 'schema':
        return schema_result(), 0
    if command == 'new':
        target = check_destination(args.output, force=args.force)
        scene = AirportScene.demo() if args.demo else AirportScene()
        with atomic_target(target) as temporary:
            scene.save(temporary)
        return {'output': str(target), **summary(scene)}, 0
    if command == 'apply':
        return apply_project(args.project, read_json(args.operations), output=args.output,
                             in_place=args.in_place, force=args.force, dry_run=args.dry_run), 0
    source = Path(args.project).resolve()
    scene = AirportScene.load(source)
    if command == 'inspect':
        if args.kind and args.kind not in KINDS | {'MOVEMENT', 'GROUP'}:
            raise CliError(f'Unknown kind: {args.kind}')
        if args.id:
            require_id(scene, args.id)
            result = {'object': objects(scene)[args.id]}
        else:
            rows = []
            for oid, obj in objects(scene).items():
                kind = obj.get('kind', 'MOVEMENT' if oid in scene.movements else 'GROUP')
                if args.kind and args.kind != kind:
                    continue
                if args.name and args.name.casefold() not in obj['name'].casefold():
                    continue
                row = {'id': oid, 'kind': kind, 'name': obj['name']}
                if kind == 'MOVEMENT':
                    row.update({'from': obj['from'], 'to': obj['to'], 'role': obj['role']})
                rows.append(row)
            result = {**summary(scene), 'objects': rows}
        if args.junctions:
            from pavement_geometry import crossings
            result['junctions'] = crossings(scene)
        return {'project': str(source), **result}, 0
    if command == 'audit':
        from scene_rules import validate_scene
        target = check_destination(args.output, source=source, force=args.force) if args.output else None
        report = validate_scene(scene)
        if target:
            with atomic_target(target) as temporary:
                temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2,
                                                allow_nan=False), encoding='utf8')
        matched = [status for status in args.fail_on if report['summary'].get(status, 0)]
        return {'project': str(source), 'report': report, 'fail_on_matched': matched,
                'output': str(target) if target else None}, 3 if matched else 0
    if command == 'route':
        require_id(scene, args.start, scene.assets)
        require_id(scene, args.end, scene.assets)
        route = scene.route(args.start, args.end, require_permit=args.require_permit)
        return {'found': route is not None, 'route': route}, 0
    if command == 'export':
        kind = args.format or Path(args.output).suffix.lstrip('.').lower()
        if kind not in FORMATS:
            raise CliError('Cannot infer export format; specify --format')
        if not 1 <= args.width <= 16000 or not 36 <= args.dpi <= 1200:
            raise CliError('width must be 1..16000; dpi must be 36..1200')
        if args.box and (not all(math.isfinite(v) for v in args.box) or
                         args.box[2] <= args.box[0] or args.box[3] <= args.box[1]):
            raise CliError('box must be finite XMIN YMIN XMAX YMAX with positive extent')
        target = check_destination(args.output, source=source, force=args.force)
        from export14 import export
        from common import MAX_PIXELS
        with atomic_target(target) as temporary:
            size = export(scene, temporary, kind=kind, mode=args.mode, width=args.width,
                          dpi=args.dpi, box=args.box, transparent=args.transparent,
                          labels=args.labels, facilities=not args.no_facilities,
                          protection=args.protection, scale_bar=args.scale_bar,
                          pixel_limit=MAX_PIXELS)
        return {'output': str(target), 'format': kind, 'mode': args.mode,
                'size': size, 'bytes': target.stat().st_size}, 0
    raise CliError(f'Unknown command: {command}')


def main(argv=None):
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8-sig' if stream is sys.stdin else 'utf-8',
                               errors='strict')
    args = None
    try:
        args = build_parser().parse_args(argv)
        # Keep stdout reserved for one protocol response even if legacy code logs.
        with redirect_stdout(sys.stderr):
            result, code = execute(args)
        response = {'ok': True, 'command': args.command, 'result': result}
    except (ValueError, KeyError, TypeError, IndexError, OSError, ImportError) as exc:
        code = 2
        response = {'ok': False, 'error': {'type': type(exc).__name__, 'message': str(exc)}}
        if isinstance(exc, ImportError):
            response['error']['hint'] = 'Install requirements.txt into the Python environment running this CLI.'
    except Exception as exc:
        import traceback
        traceback.print_exc(file=sys.stderr)
        code = 1
        response = {'ok': False, 'error': {'type': type(exc).__name__, 'message': str(exc)}}
    try:
        payload = json.dumps(response, ensure_ascii=False, allow_nan=False,
                             indent=2 if args and args.pretty else None)
    except (ValueError, TypeError) as exc:
        code = 2
        payload = json.dumps({'ok': False, 'error': {
            'type': type(exc).__name__, 'message': f'Response contains invalid JSON data: {exc}'}})
    print(payload)
    return code


if __name__ == '__main__':
    raise SystemExit(main())
