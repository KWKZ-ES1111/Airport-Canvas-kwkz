"""Local MCP tools sharing the ACP CLI's model and file-writing rules."""
import argparse
import functools
import json
import logging
import os
from pathlib import Path
import sys
import threading
from typing import Any, Literal
from contextlib import redirect_stdout

import anyio
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from acp_cli import apply_project, build_parser, execute, schema_result
from path_network import export_network, inspect_network, load_network, route_network

ROOT = Path(__file__).resolve().parents[2]


class Workspace:
    def __init__(self, directory):
        self.root = Path(directory).resolve()
        if not self.root.is_dir():
            raise ValueError(f'Workspace directory does not exist: {self.root}')

    def path(self, value):
        candidate = Path(value)
        candidate = (self.root / candidate if not candidate.is_absolute() else candidate).resolve()
        if not candidate.is_relative_to(self.root):
            raise ValueError(f'Path is outside the configured workspace: {candidate}')
        return candidate


def paginate(result, field, offset, limit):
    if offset < 0 or not 1 <= limit <= 1000:
        raise ValueError('offset must be >= 0; limit must be 1..1000')
    rows = result[field]
    return {**result, field: rows[offset:offset+limit],
            'pagination': {'offset': offset, 'limit': limit, 'total': len(rows),
                           'has_more': offset+limit < len(rows)}}


def create_server(workspace=ROOT):
    scope = Workspace(workspace)
    server = MCPServer(
        'airport-canvas', version='0.1.0', log_level='WARNING',
        instructions=(
            'Read airport_schema before editing ACP projects. Paths resolve within the configured '
            f'workspace: {scope.root}. Prefer a separate output_path; in_place must be explicit. '
            'APN snapshots support inspect and route; edit their source ACP and export_topology to regenerate. '
            'Audit findings are data, not tool failures. Model edits do not refresh an already-open GUI.'
        ),
    )
    # Model caches and legacy stdout redirection are process-wide. Serialize
    # requests while doing CPU/file work off the protocol's event loop.
    model_lock = threading.RLock()

    def tool(*, mutating=False):
        def decorate(function):
            @functools.wraps(function)
            async def wrapper(*args, **kwargs):
                def invoke():
                    with model_lock, redirect_stdout(sys.stderr):
                        try:
                            result = function(*args, **kwargs)
                            json.dumps(result, allow_nan=False)
                            return result
                        except (ValueError, KeyError, TypeError, IndexError, OSError, ImportError) as exc:
                            raise ToolError(f'{type(exc).__name__}: {exc}') from exc
                return await anyio.to_thread.run_sync(invoke)
            return server.tool(annotations=ToolAnnotations(
                read_only_hint=not mutating, destructive_hint=mutating,
                idempotent_hint=not mutating, open_world_hint=False,
            ))(wrapper)
        return decorate

    def cli(argv):
        result, _ = execute(build_parser().parse_args(argv))
        return result

    @tool()
    def airport_schema() -> dict[str, Any]:
        """Discover ACP operations/markings, APN routing, path scope and output formats."""
        return {**schema_result(), 'workspace': str(scope.root),
                'apn': {'format': 'airport-path-network', 'version': 1,
                        'tools': ['airport_inspect', 'airport_route', 'airport_export_topology'],
                        'snapshot': 'Available edges for the source ACP scenario at export time'}}

    @tool()
    def airport_list_files(directory: str = '.', recursive: bool = True,
                           offset: int = 0, limit: int = 100) -> dict[str, Any]:
        """Find local ACP/APN files; skip dependency, build and git directories."""
        base = scope.path(directory)
        if not base.is_dir():
            raise ValueError('directory must be an existing directory')
        files = []
        excluded = {'.git', '.venv', 'node_modules', '__pycache__', 'build', 'release'}
        for parent, directories, names in os.walk(base, followlinks=False):
            directories[:] = sorted(d for d in directories if d not in excluded) if recursive else []
            for name in sorted(names):
                if Path(name).suffix.lower() not in ('.acp', '.apn'):
                    continue
                try:
                    path = scope.path(Path(parent) / name)
                except ValueError:
                    continue
                files.append({'path': str(path), 'relative_path': path.relative_to(scope.root).as_posix(),
                              'format': path.suffix.lstrip('.').upper(), 'bytes': path.stat().st_size})
        return paginate({'files': files}, 'files', offset, limit)

    @tool(mutating=True)
    def airport_new(output_path: str, demo: bool = False, overwrite: bool = False) -> dict[str, Any]:
        """Create a blank or demo ACP. Existing output requires overwrite=true."""
        return cli(['new', '-o', str(scope.path(output_path)),
                    *(['--demo'] if demo else []), *(['--force'] if overwrite else [])])

    @tool()
    def airport_inspect(path: str, object_id: str | None = None, kind: str | None = None,
                        name: str | None = None, include_junctions: bool = False,
                        offset: int = 0, limit: int = 100) -> dict[str, Any]:
        """Inspect ACP or APN; use object_id for complete fields, or filter/paginate objects."""
        target = scope.path(path)
        if target.suffix.lower() == '.apn':
            if include_junctions:
                raise ValueError('Computed junction geometry is available for ACP projects only')
            result = {'project': str(target), **inspect_network(load_network(target), object_id, kind, name)}
        else:
            argv = ['inspect', str(target)]
            for flag, value in [('--id', object_id), ('--kind', kind), ('--name', name)]:
                if value is not None:
                    argv.extend([flag, value])
            if include_junctions:
                argv.append('--junctions')
            result = cli(argv)
        return paginate(result, 'objects', offset, limit) if 'objects' in result else result

    @tool(mutating=True)
    def airport_apply(path: str, operations: list[dict[str, Any]], output_path: str | None = None,
                      in_place: bool = False, overwrite: bool = False,
                      dry_run: bool = False) -> dict[str, Any]:
        """Apply an atomic ACP batch (see airport_schema). Failures roll back; dry_run never saves."""
        return apply_project(scope.path(path), operations,
                             output=str(scope.path(output_path)) if output_path is not None else None,
                             in_place=in_place, force=overwrite, dry_run=dry_run)

    @tool()
    def airport_audit(path: str, statuses: list[str] | None = None,
                      offset: int = 0, limit: int = 100) -> dict[str, Any]:
        """Review an ACP. Returns complete summary and paginated issues; findings remain data."""
        from acp_cli import STATUSES
        if statuses is not None and any(s not in STATUSES for s in statuses):
            raise ValueError(f'statuses must be selected from {STATUSES}')
        result = cli(['audit', str(scope.path(path))])
        report = result['report']
        if statuses is not None:
            report['issues'] = [row for row in report['issues'] if row['status'] in statuses]
        result['report'] = paginate(report, 'issues', offset, limit)
        return result

    @tool(mutating=True)
    def airport_export(path: str, output_path: str,
                       mode: Literal['MAP', 'F5', 'F6', 'F7', 'F8'] = 'MAP',
                       format: Literal['png', 'svg', 'gif', 'pdf', 'psd', 'pptx'] | None = None,
                       width: int = 2400, dpi: int = 150, transparent: bool = False,
                       labels: bool = False, facilities: bool = True, protection: bool = False,
                       scale_bar: bool = False, box: list[float] | None = None,
                       overwrite: bool = False) -> dict[str, Any]:
        """Export an ACP via the shared renderer; returns a local output path, size and format."""
        argv = ['export', str(scope.path(path)), '-o', str(scope.path(output_path)),
                '--mode', mode, '--width', str(width), '--dpi', str(dpi)]
        if format is not None:
            argv.extend(['--format', format])
        if box is not None:
            if len(box) != 4:
                raise ValueError('box must contain XMIN YMIN XMAX YMAX')
            argv.extend(['--box', *map(str, box)])
        for flag, enabled in [('--transparent', transparent), ('--labels', labels),
                              ('--no-facilities', not facilities), ('--protection', protection),
                              ('--scale-bar', scale_bar), ('--force', overwrite)]:
            if enabled:
                argv.append(flag)
        return cli(argv)

    @tool()
    def airport_route(path: str, start_asset: str, end_asset: str,
                      require_permit: bool = False) -> dict[str, Any]:
        """Find an ACP/APN route by asset IDs. Includes distance, path points and movement IDs."""
        target = scope.path(path)
        if target.suffix.lower() == '.apn':
            route = route_network(load_network(target), start_asset, end_asset, require_permit)
            return {'found': route is not None, 'route': route}
        return cli(['route', str(target), '--from', start_asset, '--to', end_asset,
                    *(['--require-permit'] if require_permit else [])])

    @tool(mutating=True)
    def airport_export_topology(path: str, output_path: str,
                                overwrite: bool = False) -> dict[str, Any]:
        """Export an ACP to an APN snapshot retaining centreline geometry, labels and directed routing."""
        target = scope.path(output_path)
        if target.suffix.lower() != '.apn':
            raise ValueError('Topology output must use the .apn extension')
        return export_network(scope.path(path), target, force=overwrite)

    return server


def connection_config(workspace=ROOT):
    scope = Workspace(workspace)
    return {'mcpServers': {'airport-canvas': {
        'command': str(Path(sys.executable).resolve()),
        'args': ['-B', str(ROOT / 'airport_canvas_mcp.py'), '--workspace', str(scope.root)],
        'env': {'PYTHONUTF8': '1'},
    }}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', default=str(ROOT), help='Root directory for tool paths (default: repository)')
    parser.add_argument('--print-config', action='store_true', help='Print a ready-to-use stdio client JSON config')
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf8', errors='strict')
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    if args.print_config:
        print(json.dumps(connection_config(args.workspace), ensure_ascii=False, indent=2))
        return 0
    create_server(args.workspace).run(transport='stdio')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
