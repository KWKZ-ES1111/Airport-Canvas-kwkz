"""Airport Path Network snapshots: export, inspect and route without a GUI."""
from collections import Counter
import hashlib
import heapq
import json
import math
from pathlib import Path

from airport_scene import AirportScene, PATH_KINDS
from segments18 import pieces
import chart_f8 as chart
import scene_geometry as geometry


def build_network(scene, source_hash, source_name):
    paths = {aid: a for aid, a in scene.assets.items() if a['kind'] in PATH_KINDS}
    assets = {}
    labels = []
    stations = {aid: {0., geometry.length(a['points'])} for aid, a in paths.items()}
    for m in scene.movements.values():
        for side in ('from', 'to'):
            port = m[side]
            stations[port['asset']].add(float(port['station']))

    nodes, edges, identities = {}, [], {}

    def node(aid, station, direction):
        # Use the source router's station identity tolerance, with shorter IDs
        # in the serialized graph. Keep the original float station as data.
        signature = f'{aid}@{station:.6f}/{direction}'
        if signature not in identities:
            identity = f'n{len(identities)}'
            identities[signature] = identity
            point, _ = geometry.at(paths[aid]['points'], station)
            nodes[identity] = {'asset_id': aid, 'station_m': station,
                               'direction': direction, 'point': point}
        return identities[signature]

    for aid, a in paths.items():
        p = a['props']
        length = geometry.length(a['points'])
        assets[aid] = {
            'kind': a['kind'], 'name': a['name'], 'points': a['points'],
            'length_m': length, 'width_m': p['width'], 'flow': p['flow'],
            'closed': scene.is_closed(aid), 'max_wingspan_m': p.get('maxspan'),
            'start_nodes': [node(aid, 0., direction) for direction in (1, -1)],
            'end_nodes': [node(aid, length, direction) for direction in (1, -1)],
        }
        if a['kind'] == 'RUNWAY':
            assets[aid]['designators'] = {side: p.get('label_' + side) for side in 'ab'}
            for side, point, fraction in [('a', a['points'][0], 0), ('b', a['points'][-1], 1)]:
                labels.append({'asset_id': aid, 'text': p['label_' + side],
                               'kind': 'RUNWAY_END', 'fraction': fraction, 'point': point})
        else:
            for part in pieces(a):
                fraction = chart.taxi_label_fraction(chart.settings(scene), aid, part)
                point, _ = geometry.at(a['points'], fraction * length)
                labels.append({'asset_id': aid, 'segment_id': part['id'],
                               'text': part['name'], 'kind': 'ROUTE_NAME',
                               'fraction': fraction, 'point': point})
        ordered = sorted(stations[aid])
        for station in ordered:
            for direction in (1, -1):
                node(aid, station, direction)
        if scene.is_closed(aid) or p.get('maxspan') is not None and scene.scenario['aircraft_wingspan'] > p['maxspan']:
            continue
        for lo, hi in zip(ordered, ordered[1:]):
            distance = geometry.length(geometry.subpath(a['points'], lo, hi))
            if p['flow'] != 'REVERSE':
                edges.append({'from': node(aid, lo, 1), 'to': node(aid, hi, 1),
                              'length_m': distance, 'asset_id': aid})
            if p['flow'] != 'FORWARD':
                edges.append({'from': node(aid, hi, -1), 'to': node(aid, lo, -1),
                              'length_m': distance, 'asset_id': aid})

    connections = {}
    for mid, m in scene.movements.items():
        first, last = m['from'], m['to']
        connection_points = scene.movement_path(mid)
        length = geometry.length(connection_points)
        connections[mid] = {
            'name': m['name'], 'role': m['role'], 'from': dict(first), 'to': dict(last),
            'length_m': length, 'enabled': m['enabled'], 'bidirectional': m['bidirectional'],
            'max_wingspan_m': m.get('maxspan'), 'stopbar': m['stopbar'],
            'runway_related': any(paths[m[side]['asset']]['kind'] == 'RUNWAY' for side in ('from', 'to')),
        }
        if len(connection_points) > 2:
            connections[mid]['points'] = connection_points
        if scene.movement_available(m):
            edges.append({'from': node(first['asset'], first['station'], first['direction']),
                          'to': node(last['asset'], last['station'], last['direction']),
                          'length_m': length, 'connection_id': mid})
        if m['bidirectional'] and scene.movement_available(m, True):
            edges.append({'from': node(last['asset'], last['station'], -last['direction']),
                          'to': node(first['asset'], first['station'], -first['direction']),
                          'length_m': length, 'connection_id': mid})
    return {
        'format': 'airport-path-network', 'version': 1,
        'name': scene.data['meta']['name'], 'units': 'm',
        'coordinate_system': scene.data['meta']['crs'],
        'source': {'file': source_name, 'sha256': source_hash},
        'routing': {
            'snapshot': 'current scenario, available directed edges',
            'status': 'PREVIEW_NOT_CLEARANCE',
            'aircraft_wingspan_m': scene.scenario['aircraft_wingspan'],
            'require_permit_default': False,
            'permitted_connections': scene.scenario['permitted_movements'],
            'direction': '+1 follows the stored asset points; -1 is the reverse direction',
            'start': 'Use assets[id].start_nodes to match ACP asset-to-asset routing',
            'end': 'Use assets[id].end_nodes to match ACP asset-to-asset routing',
            'zero_weight_edges': 'Valid topology transfers; do not remove them',
            'labels': 'World metre anchors with saved along-line positions; no F8 renderer required',
        },
        'assets': assets, 'connections': connections, 'labels': labels,
        'nodes': nodes, 'edges': edges,
    }


def validate_network(data):
    if not isinstance(data, dict) or data.get('format') != 'airport-path-network' or data.get('version') != 1:
        raise ValueError('Expected Airport Path Network version 1')
    for key in ('assets', 'connections', 'nodes', 'routing'):
        if not isinstance(data.get(key), dict):
            raise ValueError(f'APN {key} must be an object')
    if not isinstance(data.get('edges'), list) or not isinstance(data.get('labels'), list):
        raise ValueError('APN edges and labels must be arrays')
    for node_id, node in data['nodes'].items():
        if (node.get('asset_id') not in data['assets'] or type(node.get('direction')) is not int
                or node['direction'] not in (-1, 1)):
            raise ValueError(f'Invalid APN node: {node_id}')
        station = node.get('station_m')
        if type(station) not in (int, float) or not math.isfinite(station) or station < 0:
            raise ValueError(f'Invalid APN station: {node_id}')
    for aid, asset in data['assets'].items():
        if not isinstance(asset.get('name'), str):
            raise ValueError(f'Invalid APN asset name: {aid}')
        for field in ('start_nodes', 'end_nodes'):
            if not isinstance(asset.get(field), list) or not asset[field]:
                raise ValueError(f'Missing APN {field}: {aid}')
            for identity in asset[field]:
                if identity not in data['nodes'] or data['nodes'][identity]['asset_id'] != aid:
                    raise ValueError(f'Invalid APN {field}: {aid}')
    for edge in data['edges']:
        if edge.get('from') not in data['nodes'] or edge.get('to') not in data['nodes']:
            raise ValueError('APN edge references an unknown node')
        weight = edge.get('length_m')
        if type(weight) not in (int, float) or not math.isfinite(weight) or weight < 0:
            raise ValueError('APN edge weights must be finite and non-negative')
        if ('asset_id' in edge) == ('connection_id' in edge):
            raise ValueError('APN edge requires exactly one asset_id or connection_id')
        if 'asset_id' in edge and edge['asset_id'] not in data['assets']:
            raise ValueError('APN edge references an unknown asset')
        if 'connection_id' in edge and edge['connection_id'] not in data['connections']:
            raise ValueError('APN edge references an unknown connection')
    return data


def load_network(path):
    from airport_scene import MAX_PROJECT_BYTES
    from acp_cli import reject_constant
    path = Path(path)
    if path.stat().st_size > MAX_PROJECT_BYTES:
        raise ValueError('APN exceeds 110 MB input budget')
    return validate_network(json.loads(path.read_text(encoding='utf-8-sig'), parse_constant=reject_constant))


def export_network(project, output, force=False):
    from acp_cli import atomic_target, check_destination
    from airport_scene import MAX_PROJECT_BYTES
    project = Path(project).resolve()
    target = check_destination(output, source=project, force=force)
    if project.stat().st_size > MAX_PROJECT_BYTES:
        raise ValueError('Scene exceeds 110 MB input budget')
    payload = project.read_bytes()
    scene = AirportScene(json.loads(payload.decode('utf-8-sig')))
    data = build_network(scene, hashlib.sha256(payload).hexdigest(), project.name)
    validate_network(data)
    with atomic_target(target) as temporary:
        temporary.write_text(json.dumps(data, ensure_ascii=False, separators=(',', ':'), allow_nan=False),
                             encoding='utf8')
    return {'output': str(target), 'bytes': target.stat().st_size, **network_summary(data)}


def network_summary(data):
    return {'format': data['format'], 'version': data['version'], 'name': data.get('name'),
            'counts': {key: len(data[key]) for key in ('assets', 'connections', 'labels', 'nodes', 'edges')},
            'asset_kinds': dict(Counter(a['kind'] for a in data['assets'].values())),
            'routing': data['routing']}


def inspect_network(data, object_id=None, kind=None, name=None):
    if object_id:
        for section in ('assets', 'connections', 'nodes'):
            if object_id in data[section]:
                return {'section': section, 'object': data[section][object_id],
                        'labels': [row for row in data['labels'] if row['asset_id'] == object_id]}
        raise ValueError(f'APN object not found: {object_id}')
    if kind and kind not in {a['kind'] for a in data['assets'].values()} | {'MOVEMENT'}:
        raise ValueError(f'Unknown APN kind: {kind}')
    rows = []
    for section in ('assets', 'connections'):
        for oid, row in data[section].items():
            row_kind = row.get('kind', 'MOVEMENT')
            if kind and row_kind != kind or name and name.casefold() not in row['name'].casefold():
                continue
            rows.append({'id': oid, 'kind': row_kind, 'name': row['name']})
    return {**network_summary(data), 'objects': rows}


def route_network(data, start_asset, end_asset, require_permit=False):
    for aid in (start_asset, end_asset):
        if aid not in data['assets']:
            raise ValueError(f'APN asset not found: {aid}')
    graph = {}
    for edge in data['edges']:
        mid = edge.get('connection_id')
        if mid and require_permit:
            connection = data['connections'][mid]
            if connection['runway_related'] and (mid not in data['routing']['permitted_connections'] or
                                                  connection['stopbar'] != 'OFF'):
                continue
        graph.setdefault(edge['from'], []).append(edge)
    target = set(data['assets'][end_asset]['end_nodes'])
    starts = data['assets'][start_asset]['start_nodes']
    queue = [(0., node) for node in starts]
    heapq.heapify(queue)
    best = {node: 0. for node in starts}
    previous = {}
    while queue:
        distance, current = heapq.heappop(queue)
        if distance > best[current]:
            continue
        if current in target:
            used = []
            while current in previous:
                edge = previous[current]
                used.append(edge)
                current = edge['from']
            used.reverse()
            points, movements, assets = [], [], []
            for edge in used:
                first, last = data['nodes'][edge['from']], data['nodes'][edge['to']]
                aid, mid = edge.get('asset_id'), edge.get('connection_id')
                if aid:
                    lo, hi = sorted((first['station_m'], last['station_m']))
                    path = geometry.subpath(data['assets'][aid]['points'], lo, hi)
                    if first['direction'] < 0:
                        path.reverse()
                    if not assets or assets[-1] != aid:
                        assets.append(aid)
                else:
                    connection = data['connections'][mid]
                    path = connection.get('points')
                    if path is None:
                        path = [first['point'], last['point']]
                    else:
                        port = connection['from']
                        forward = (first['asset_id'] == port['asset'] and
                                   abs(first['station_m']-port['station']) < 1e-5 and
                                   first['direction'] == port['direction'])
                        if not forward:
                            path = list(reversed(path))
                    movements.append(mid)
                for point in path:
                    if not points or point != points[-1]:
                        points.append(point)
            return {'length': distance, 'points': points, 'movements': movements,
                    'assets': assets, 'names': [data['assets'][aid]['name'] for aid in assets],
                    'status': 'PREVIEW_NOT_CLEARANCE'}
        for edge in graph.get(current, ()):
            candidate = distance + edge['length_m']
            if candidate < best.get(edge['to'], math.inf):
                best[edge['to']] = candidate
                previous[edge['to']] = edge
                heapq.heappush(queue, (candidate, edge['to']))
    return None
