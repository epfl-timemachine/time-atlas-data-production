"""Rebuild board_registration.json when either source image set changes.

Run from the dataset folder with the production venv (including OpenCV):
    python src/register_boards.py ~/sommarioni_qgis ~/sommmarioni_cadastral_sheet

The QGIS mosaic and the street shapefile use Monte Mario / Italy zone 2
(EPSG:3004). Some of the mosaic's GeoTIFFs omit the CRS tag. Their affine
transforms are already in the project CRS. Each footprint is in metres;
the fitted transform returns pixels of the original, uncropped IIIF painting.
The reserved-match error measures raster-to-scan registration accuracy.
"""
import argparse
import csv
import json
from pathlib import Path

import cv2
import geopandas as gpd
import numpy as np
import rasterio
from PIL import Image
from rasterio.enums import Resampling
from rasterio.features import shapes
from shapely.geometry import Polygon, box, mapping, shape
from shapely.ops import unary_union

from board_annotations import polynomial

SRC = Path(__file__).resolve().parent
INVENTORY = SRC.parents[1] / 'venice-1808-sommarioni/src/maps_width_height_format.csv'


def register(raster, scan, size):
    # Match the very same ink in the rectified raster and original painting.
    # Use pixel edges as the coordinate origin throughout (SIFT uses pixel centres).
    scale = min(1, 2700 / max(raster.shape))
    h, w = [round(n * scale) for n in raster.shape]
    rgb = raster.read([1, 2, 3], out_shape=(3, h, w), resampling=Resampling.bilinear)
    gray = cv2.cvtColor(rgb.clip(0, 255).astype('uint8').transpose(1, 2, 0), cv2.COLOR_RGB2GRAY)
    with Image.open(scan) as im:
        if im.size != size:
            raise ValueError(f'{scan.name} differs from IIIF inventory dimensions {size}')
    original = cv2.imread(str(scan), cv2.IMREAD_REDUCED_GRAYSCALE_2)
    sift = cv2.SIFT_create(nfeatures=18000)
    ka, da = sift.detectAndCompute(gray, None)
    kb, db = sift.detectAndCompute(original, None)
    matcher = cv2.FlannBasedMatcher(dict(algorithm=1, trees=5), dict(checks=64))
    pairs = [m for m, n in matcher.knnMatch(da, db, k=2) if m.distance < .7 * n.distance]
    # Use one correspondence per scan feature.
    pairs = {m.trainIdx: m for m in sorted(pairs, key=lambda m: -m.distance)}.values()
    a = (np.array([ka[m.queryIdx].pt for m in pairs]) + .5) / [w, h]
    b = (np.array([kb[m.trainIdx].pt for m in pairs]) + .5) * size / original.shape[::-1]
    train = np.arange(len(a)) % 5 != 0
    affine, _ = cv2.estimateAffine2D(a[train], b[train], ransacReprojThreshold=35)
    basis = polynomial(a)
    error = np.linalg.norm(basis[:, [1, 2, 0]] @ affine.T - b, axis=1)
    for threshold in (100, 45, 25, 15, 8):
        keep = train & (error < threshold)
        design = basis[keep]
        if keep.sum() < 80 or np.linalg.matrix_rank(design) != design.shape[1]:
            raise ValueError(f'Insufficient independent matches for {scan}')
        coefficients = np.linalg.lstsq(design, b[keep], rcond=None)[0]
        error = np.linalg.norm(basis @ coefficients - b, axis=1)
    # Assess reserved correspondences, using the coarse affine only to remove false SIFT matches.
    check = ~train & (np.linalg.norm(basis[:, [1, 2, 0]] @ affine.T - b, axis=1) < 100)
    p95 = float(np.percentile(error[check], 95))
    print(scan.name, 'fit', int(keep.sum()), 'held out', int(check.sum()), 'p95 px', round(p95, 2), flush=True)
    if check.sum() < 20 or p95 > 10:
        raise ValueError(f'Poor held-out registration for {scan}')
    return coefficients.tolist(), int(check.sum()), round(p95, 2)


def ink_footprint(raster, scan, coefficients, size):
    # The cropped GIS rasters have black or white fill around irregular sheet edges.
    # Retain the mapped paper, bridging small uninked patches in the scan.
    h, w = (max(1, n // 12) for n in raster.shape)
    rgb = raster.read([1, 2, 3], out_shape=(3, h, w))
    valid = (rgb.min(axis=0) < 248) & (rgb.max(axis=0) > 60)
    mask = cv2.morphologyEx(valid.astype('uint8'), cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    transform = raster.transform * raster.transform.scale(raster.width / w, raster.height / h)
    polygons = [shape(p) for p, _ in shapes(mask, mask=mask.astype(bool), transform=transform)]
    # White spaces within a mapped neighbourhood can be streets and squares.
    footprint = unary_union([Polygon(p.exterior) for p in polygons if p.area > 8])

    # Trace the paper in the original photograph. The rectified mosaic sometimes
    # includes dark mounting board or a colour scale beyond a sheet edge.
    photo = cv2.imread(str(scan), cv2.IMREAD_REDUCED_COLOR_8)
    paper = cv2.medianBlur((photo[:, :, 2] > 115).astype('uint8'), 5)
    contours, _ = cv2.findContours(paper, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    paper.fill(0)
    cv2.drawContours(paper, [max(contours, key=cv2.contourArea)], -1, 1, cv2.FILLED)
    paper = cv2.erode(paper, np.ones((3, 3), np.uint8))
    y, x = np.indices((h, w))
    xy = np.column_stack([(x.ravel() + .5) / w, (y.ravel() + .5) / h])
    native_pixels = polynomial(xy) @ coefficients
    px, py = np.floor(native_pixels * photo.shape[1::-1] / np.array(size)).astype(int).T
    inside = (px >= 0) & (py >= 0) & (px < photo.shape[1]) & (py < photo.shape[0])
    sampled = np.zeros(inside.shape, dtype='uint8')
    sampled[inside] = paper[py[inside], px[inside]]
    sampled = sampled.reshape(h, w)
    paper_shapes = [shape(p) for p, _ in shapes(sampled, mask=sampled.astype(bool), transform=transform)]
    return footprint.intersection(unary_union(paper_shapes)).simplify(0.5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('rectified', type=Path)
    parser.add_argument('scans', type=Path)
    args = parser.parse_args()
    streets = gpd.read_file(SRC / '1808_TOPONOMASTICA.shp').to_crs(3004)
    with INVENTORY.open() as stream:
        sizes = {r['filename']: [int(r['width']), int(r['height'])] for r in csv.DictReader(stream)}
    boards = {}
    for path in sorted(args.rectified.glob('Fg_*_cropped.tif')):
        sheet = 'fg.' + path.name.split('_')[1]
        scan = args.scans / (sheet + '.jpg')
        with rasterio.open(path) as raster:
            if raster.crs and raster.crs.to_epsg() != 3004:
                raise ValueError(f'Unexpected CRS for {path}')
            if not streets.intersects(box(*raster.bounds)).any():
                continue
            cv2.setRNGSeed(1808)
            fit, count, p95 = register(raster, scan, tuple(sizes[scan.name]))
            boards[sheet] = dict(size=sizes[scan.name], bounds=list(raster.bounds),
                                 footprint=mapping(ink_footprint(raster, scan, fit, sizes[scan.name])), coefficients=fit,
                                 held_out_matches=count, p95_pixels=p95)
    covers = unary_union([shape(board['footprint']) for board in boards.values()])
    missing = streets.geometry.notna() & ~streets.intersects(covers)
    if missing.any() or not boards:
        raise ValueError(f'Incomplete calibration: {missing.sum()} segments outside registered sheets')
    (SRC / 'board_registration.json').write_text(json.dumps(boards, separators=(',', ':')) + '\n')


if __name__ == '__main__':
    main()
