"""Project street segments in EPSG:3004 onto their existing Sommarioni IIIF canvases.

Both street producers read the saved board calibration and the sister dataset's
generated map manifest. Street HRs are annotation bodies. Each annotation page
targets one board, with the street trace in canvas pixels and a padded crop for
the TimeAtlas thumbnail service. street_thumbnails.csv lists the board showing
the longest portion of each HR. The standalone collection also links crossings.
"""
import csv
import json
import math
from collections import defaultdict
from dataclasses import dataclass
from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np
from shapely import get_parts, segmentize
from shapely.geometry import LineString, box, shape
from timeatlas.DocumentModel import Annotation

MANIFEST_ID = 'd212c3b3-c943-5d2d-8d6e-e4258a33e6b8'
SRC = Path(__file__).resolve().parent


@dataclass
class BoardMatch:
    metres: float
    sheet: str
    canvas_id: str
    thumbnail: str
    annotation: dict


def polynomial(xy):
    """Cubic basis on the unit square of the rectified raster, from its top left."""
    x, y = np.asarray(xy).T
    return np.column_stack([np.ones_like(x), x, y, x*x, x*y, y*y, x**3, x*x*y, x*y*y, y**3])


def canvas_region(line, registration, canvas):
    west, south, east, north = registration['bounds']
    width, height = registration['size']
    frame = box(0, 0, width, height)
    paths = []
    visible_metres = 0.
    for part in get_parts(line):
        if part.geom_type != 'LineString' or part.length == 0:
            continue
        coords = np.asarray(segmentize(part, 5).coords)
        normalized = (coords - [west, north]) / [east - west, south - north]
        pixels = polynomial(normalized) @ registration['coefficients']
        projected = LineString(pixels)
        # A rectified TIFF may include a few pixels beyond the original scan at a seam.
        on_canvas = projected.intersection(frame)
        if on_canvas.length:
            visible_metres += part.length * on_canvas.length / projected.length
            paths.extend(np.asarray(piece.coords) for piece in get_parts(on_canvas)
                         if piece.geom_type == 'LineString')
    if not paths:
        return None
    points = np.concatenate(paths)
    # Include surrounding buildings so that even a short bridge or a vertical line is legible.
    span = np.ptp(points, axis=0)
    padding = max(100, math.ceil(.1 * span.max()))
    margin = np.maximum(padding, np.ceil(((span.max() + 2 * padding) / 2 - span) / 2)).astype(int)
    x, y = np.maximum(0, np.floor(points.min(axis=0)).astype(int) - margin)
    right, bottom = np.minimum([width, height], np.ceil(points.max(axis=0)).astype(int) + margin)
    xywh = f'{x},{y},{right-x},{bottom-y}'
    polylines = []
    for path in paths:
        pairs = ' '.join(f'{a:.1f},{b:.1f}' for a, b in path)
        polylines.append(f'<polyline points="{pairs}" />')
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}">'
           f'<g fill="none" stroke="red" stroke-width="3">{"".join(polylines)}</g></svg>')
    target = {'type': 'SpecificResource', 'source': canvas['id'], 'selector': [
        {'type': 'FragmentSelector', 'conformsTo': 'http://www.w3.org/TR/media-frags/',
         'value': f'xywh=pixel:{xywh}'},
        {'type': 'SvgSelector', 'value': svg},
    ]}
    service = canvas['items'][0]['items'][0]['body']['service'][0]['id']
    size = min(320, max(right-x, bottom-y))
    return target, f'{service}/{xywh}/!{size},{size}/0/default.jpg', visible_metres


def write_annotations(dataset_dir, manager, records):
    """One annotation per HR and intersected board, one preferred thumbnail per HR."""
    source = dataset_dir.parent / 'venice-1808-sommarioni/iiif/manifests' / f'{MANIFEST_ID}.json'
    manifest = json.loads(source.read_bytes())
    canvases = {c['label']['it'][0]: c for c in manifest['items']}
    if manifest['id'] != MANIFEST_ID or len(canvases) != len(manifest['items']):
        raise ValueError(f'Unexpected map manifest at {source}')
    boards = []
    for sheet, registration in json.loads((SRC / 'board_registration.json').read_bytes()).items():
        canvas = canvases.get('maps/' + sheet)
        if canvas is None or [canvas['width'], canvas['height']] != registration['size']:
            raise ValueError(f'Regenerate the Sommarioni map manifest: missing or resized {sheet}')
        boards.append((sheet, canvas, registration, shape(registration['footprint'])))

    pages = defaultdict(list)
    thumbnails = {}
    for hr, name, geometry in records:
        candidates = []
        if hr in thumbnails:
            raise ValueError(f'Duplicate street record {hr}')
        for sheet, canvas, registration, footprint in boards:
            if not footprint.intersects(geometry):
                continue
            visible = geometry.intersection(footprint)
            if visible.length == 0:
                continue
            region = canvas_region(visible, registration, canvas)
            if region is None:
                continue
            target, url, length = region
            annotation = Annotation(id=hr, hr_id=hr, value=escape(name) if name else None,
                                    lang='it' if name else None).to_iiif(manager, canvas['id'])
            annotation['target'] = [target]
            # TimeAtlas derives the HR thumbnail from the canvas image service and FragmentSelector.
            candidates.append(BoardMatch(length, sheet, canvas['id'], url, annotation))
        if not candidates:
            raise ValueError(f'No mapped portion of street {hr} ({name})')
        primary = max(candidates, key=lambda match: (match.metres, match.sheet))
        thumbnails[hr] = (hr, name, primary.sheet, primary.canvas_id,
                          round(primary.metres / geometry.length, 5), primary.thumbnail)
        for match in candidates:
            # Small edge slivers can arise from imperfect joins between the GIS sheets.
            if match is primary or match.metres >= min(5, .1 * geometry.length):
                pages[match.canvas_id].append(match.annotation)

    if not thumbnails:
        raise ValueError('No street records supplied')
    collection_id = manager._generate_uuid(f'{MANIFEST_ID}/street-annotations')
    collection = {
        '@context': 'http://www.w3.org/ns/anno.jsonld',
        'id': collection_id, 'type': 'AnnotationCollection',
        'label': {'it': ['Toponimi stradali del catasto napoleonico di Venezia']},
        'total': sum(map(len, pages.values())),
        'items': [{'id': manager._generate_uuid(f'{collection_id}/{cid}'), 'type': 'AnnotationPage',
                   'items': pages[cid]} for cid in pages],
    }
    output = dataset_dir / 'annotations/annotation-collections' / f'{collection_id}.json'
    output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile('w', dir=output.parent, delete=False, encoding='utf-8') as stream:
        json.dump(collection, stream, ensure_ascii=False, indent=2)
    temporary = Path(stream.name)
    temporary.chmod(0o644)
    temporary.replace(output)
    with NamedTemporaryFile('w', dir=dataset_dir, newline='', delete=False, encoding='utf-8') as stream:
        writer = csv.writer(stream)
        writer.writerow(['historical_record', 'name', 'board', 'canvas', 'fraction_on_board', 'thumbnail'])
        writer.writerows(thumbnails.values())
    temporary = Path(stream.name)
    temporary.chmod(0o644)
    temporary.replace(dataset_dir / 'street_thumbnails.csv')
    print(f'{len(thumbnails)} street thumbnails, {collection["total"]} annotations, {len(pages)} boards.')
