"""Trace the visible Sommarioni leaves in original scan coordinates."""
import argparse
import csv
import io
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from threading import Lock
from zipfile import ZipFile

import cv2
import numpy as np
from PIL import Image
from shapely.geometry import Polygon, box
from src.sommarioni_manifests import native_registry_canvases

HERE = Path(__file__).resolve().parent
HEIGHTS = np.array([.04, .12, .25, .375, .50, .625, .75, .88, .96])


def registry_canvases():
    return native_registry_canvases(HERE)


def decode_scan(data, label, size):
    with Image.open(io.BytesIO(data)) as source:
        if list(source.size) != size:
            raise ValueError(f"Canvas and JPEG dimensions differ on {label}")
    return cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_REDUCED_GRAYSCALE_4)


def overlap_offset(left, right):
    """Register the duplicated strip. Return right-to-left translation in native pixels."""
    # JPEG DCT decoding and this decimation use the same sampling interval on both crops.
    a = cv2.GaussianBlur(left, (3, 3), .7)[::2, ::2]
    b = cv2.GaussianBlur(right, (3, 3), .7)[::2, ::2]
    h, w = a.shape
    bh, bw = b.shape
    y0 = max(20, round(.09 * bh), bh - h + 12)
    left_start = round(.66 * w)
    candidates = set()
    for fraction in (.035, .065, .095):
        strip = b[y0:bh-y0, :round(fraction*bw)]
        score = cv2.matchTemplate(a[:, left_start:], strip, cv2.TM_CCOEFF_NORMED)
        _, _, _, (x, y) = cv2.minMaxLoc(score)
        candidates.update((left_start+x+i, y-y0) for i in (-1, 0, 1))
    best = (float("inf"), 0, 0)
    for x, rough_y in candidates:
        overlap = w-x
        for y in set(range(-30, 31)) | set(range(rough_y-5, rough_y+6)):
            lo, hi = max(0, -y), min(bh, h-y)
            l = a[lo+y:hi+y:4, x::2]
            r = b[lo:hi:4, :overlap:2]
            err = cv2.norm(l, r, cv2.NORM_L1) / l.size
            best = min(best, (err, x, y))
    _, dx, dy = best
    lo, hi = max(0, -dy), min(bh, h-dy)
    l, r = a[lo+dy:hi+dy, dx:], b[lo:hi, :w-dx]
    corr = float(cv2.matchTemplate(l, r, cv2.TM_CCOEFF_NORMED)[0, 0])
    if corr < .9 or cv2.norm(l, r, cv2.NORM_L1) / l.size > 12:
        raise ValueError(f"Unverified facing scans (overlap correlation {corr:.3f})")
    # Local quarter-resolution matches refine fractional shifts from the coarser search.
    offsets = []
    strip_width = 2*(w-dx)-14
    for y in np.linspace(.13, .82, 6):
        by = round(y*right.shape[0])
        patch = right[by:by+75, 6:6+strip_width]
        x0, y0 = 2*dx+2, by+2*dy-4
        window = left[y0:y0+83, x0:x0+strip_width+8]
        if window.shape != (83, strip_width+8):
            continue
        s = cv2.matchTemplate(window, patch, cv2.TM_CCOEFF_NORMED)
        _, peak, _, (xx, yy) = cv2.minMaxLoc(s)
        if peak > .8 and 0 < xx < 8 and 0 < yy < 8:
            def subpixel(u, v, z):
                denom = float(u) - 2*float(v) + float(z)
                return .5*(float(u)-float(z))/denom if denom < -1e-6 else 0.
            offsets.append((x0+xx+subpixel(*s[yy, xx-1:xx+2])-6,
                            y0+yy+subpixel(*s[yy-1:yy+2, xx])-by))
    offset = np.median(offsets, axis=0)*4 if offsets else np.array([dx, dy])*8
    return np.round(offset, 1), round(corr, 4)


def binding_path(scan, size, controls):
    """Refine the measured crease locally without jumping to the printed column rules."""
    w, h = size
    ys = np.linspace(0, h, 51)
    seed = np.interp(ys/h, HEIGHTS, controls)
    radius = max(3, round(.0035*w/4))
    offsets = np.arange(-radius, radius+1)
    gray = scan.astype(np.float32)
    smooth = cv2.GaussianBlur(gray, (0, 0), 3, sigmaY=1)
    ridge = np.clip(smooth-gray, 0, 17)
    grad = np.minimum(abs(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3))/8, 15)
    strength = ridge + .65*grad
    scores = []
    for yc, xc in zip(ys, seed):
        rr = int(np.clip(yc/4, .045*len(scan), .95*len(scan)))
        cx = round(xc/4)
        cols = (cx+offsets).clip(0, scan.shape[1]-1)
        rows = strength[max(0,rr-16):rr+17, cols]
        scores.append(np.median(rows, axis=0) - .36*abs(offsets))
    dist = abs(offsets[:, None]-offsets)
    value = scores[0]
    back = []
    for row in scores[1:]:
        cost = value[:, None] - 1.1*dist
        back.append(cost.argmax(axis=0))
        value = row + cost.max(axis=0)
    path = [value.argmax()]
    for prev in reversed(back):
        path.append(prev[path[-1]])
    return np.column_stack((seed + 4*offsets[path[::-1]], ys))


def visible_outline(scan, size, fold, side):
    w, h = size
    sh, sw = scan.shape
    central = scan[sh//5:4*sh//5:4, sw//4:3*sw//4:4]
    level = float(np.median(central))
    threshold = level * (.55 if side == "cover" else .80)
    smooth = cv2.medianBlur(scan, 5)
    foreground = np.uint8(smooth > threshold)
    if fold is not None:
        cut = np.interp(np.arange(sh)*4+2, fold[:, 1], fold[:, 0])
        xx = np.arange(sw)*4+2
        # The gutter is inside the book. Shadow and ink here can be much darker
        # than paper at the outer edges, particularly near the foot of register 6.
        if side in ("left", "right"):
            near_gutter = abs(xx-cut[:, None]) < .07*w
            foreground |= (near_gutter & (smooth > .40*level)).astype(np.uint8)
    # Bridge small strokes that meet the paper edge, then recover the external silhouette.
    foreground = cv2.morphologyEx(foreground, cv2.MORPH_CLOSE,
                                  cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9)))
    if fold is not None:
        # Leave a narrow guard strip for the exact vector cut. Raster pixel
        # centres on opposite sides otherwise leave a visible hairline gap.
        keep = xx <= cut[:, None]+16 if side == "left" else xx >= cut[:, None]-16
        foreground &= keep.astype(np.uint8)
    contours, _ = cv2.findContours(foreground, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    contour = max(contours, key=cv2.contourArea)
    points = cv2.approxPolyDP(contour, 1.05, True)[:, 0, :].astype(int)*4 + 2
    points = points.clip([0, 0], [w, h])
    shape = Polygon(points)
    if not shape.is_valid:
        shape = shape.buffer(0)
    if fold is not None:
        ys = np.unique(np.clip(np.r_[0, fold[:, 1], h], 0, h))
        seam = np.column_stack((np.interp(ys, fold[:, 1], fold[:, 0]), ys))
        outside_x = 0 if side == "left" else w
        half = Polygon([(outside_x, 0), *seam, (outside_x, h)])
        shape = shape.intersection(half, grid_size=1)
    if shape.geom_type != "Polygon":
        shape = max((p for p in shape.geoms if p.geom_type == "Polygon"), key=lambda p: p.area)
    points = np.rint(shape.exterior.coords[:-1]).astype(int)
    shape = Polygon(points)
    if not shape.is_valid or not .43*w*h < shape.area <= w*h:
        raise ValueError("Paper segmentation produced an invalid outline")
    return points, shape


def inner_rectangle(shape):
    """Find a large contained IIIF crop on a grid, then expand to integer pixel edges."""
    x0,y0,x1,y1 = map(int, shape.bounds)
    step = max(8, round((y1-y0)/170))
    ww, hh = (x1-x0)//step+1, (y1-y0)//step+1
    img = np.zeros((hh+2,ww+2), np.uint8)
    pts = np.rint((np.asarray(shape.exterior.coords)-[x0,y0])/step).astype('int32')+1
    cv2.fillPoly(img, [pts], 1)
    img = cv2.erode(img, np.ones((3,3), np.uint8))[1:-1,1:-1]
    heights = np.zeros(ww+1, int)
    best_area, bounds = 0, None
    for iy, row in enumerate(img):
        heights[:-1] = (heights[:-1]+1)*row
        stack = []
        for ix, height in enumerate(heights):
            start = ix
            while stack and stack[-1][1] > height:
                start, prev = stack.pop()
                area = (ix-1-start)*(prev-1)
                if area > best_area:
                    best_area, bounds = area, [start, iy-prev+1, ix-1, iy]
            if not stack or stack[-1][1]<height:
                stack.append((start, height))
    a = np.asarray(bounds)*step+[x0,y0,x0,y0]
    while not shape.covers(box(*a)):
        a += [1,1,-1,-1]
        if a[0]>=a[2] or a[1]>=a[3]:
            raise ValueError("Could not inscribe a rectangle in the page")
    for i, limit in enumerate((x0,y0,x1,y1)):
        low, high = 0, abs(int(a[i])-limit)
        sign = -1 if i<2 else 1
        while low < high:
            mid = (low+high+1)//2
            test = a.copy()
            test[i] += sign*mid
            if shape.covers(box(*test)):
                low = mid
            else:
                high = mid-1
        a[i] += sign*low
    return [int(a[0]), int(a[1]), int(a[2]-a[0]), int(a[3]-a[1])]


def build(archive_path, output, workers, media_dir=None):
    canvases = registry_canvases()
    with (HERE/"src/page_gutter_guides.csv").open() as stream:
        guides = list(csv.DictReader(stream))
    expected = [k for g in guides for k in (g["page"], g["facing_page"]) if k]
    if sorted(expected) != sorted(canvases):
        raise ValueError("Gutter inventory differs from the registry canvas inventory")
    cv2.setNumThreads(1)
    with (nullcontext() if media_dir else ZipFile(archive_path)) as archive:
        members = {}
        for name in archive.namelist() if archive else ():
            label = "/".join(Path(name).with_suffix("").parts[-2:])
            if name.lower().endswith(".jpg") and label in canvases:
                if label in members:
                    raise ValueError(f"Duplicate JPEG for {label}")
                members[label] = name

        read_lock = Lock()

        def process(g):
            label, mate, side = g["page"], g["facing_page"], g["side"]
            def read(k):
                if media_dir:
                    data = (media_dir/(canvases[k]["canvas"]+".jpg")).read_bytes()
                else:
                    with read_lock:
                        data = archive.read(members[k])
                return decode_scan(data, k, canvases[k]["size"])
            right = read(label)
            controls = [int(v) for k,v in g.items() if k.startswith("x_at_") and v]
            fold = binding_path(right, canvases[label]["size"], controls) if controls else None
            scans = [(label, side, right, fold)]
            pairing = None
            if mate:
                left = read(mate)
                try:
                    offset, corr = overlap_offset(left, right)
                except ValueError as e:
                    raise ValueError(f"{mate} / {label}: {e}") from e
                pairing = dict(left=mate, right=label, right_to_left_xy=offset.tolist(), correlation=corr)
                scans.append((mate, "left", left, fold + offset))
            result = {}
            for key, position, scan, crease in scans:
                try:
                    outline, shape = visible_outline(scan, canvases[key]["size"], crease, position)
                    inner = inner_rectangle(shape)
                except Exception as e:
                    raise ValueError(f"{key}: {e}") from e
                x,y,x1,y1 = map(int, shape.bounds)
                result[key] = dict(**canvases[key], position=position,
                                   facing_page=(mate if key==label else label) or None,
                                   polygon=outline.tolist(), bbox_xywh=[x,y,x1-x,y1-y],
                                   iiif_region=inner, rotation=0)
            return result, pairing

        pages, spreads = {}, []
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for page_rows, pair in pool.map(process, guides):
                pages.update(page_rows)
                if pair:
                    spreads.append(pair)
    header = dict(version=1, coordinate_system="Original canvas pixels, x right and y down; polygons close implicitly.",
                  iiif_region="Contained rectangular crop [x,y,width,height]. Request {image_service}/{region}/max/{rotation}/default.jpg. bbox_xywh encloses the exact polygon.",
                  spread_transform="For a facing pair, add right_to_left_xy to a right-image point to locate it in the left image coordinate system.")
    output.parent.mkdir(parents=True, exist_ok=True)
    temp = output.with_suffix(".json.tmp")
    with temp.open("w", encoding="utf-8") as f:
        f.write(json.dumps(header, indent=2, ensure_ascii=False)[:-2]+',\n  "pages": {\n')
        f.write(",\n".join(f'    {json.dumps(k)}: '+json.dumps(pages[k],separators=(",",":")) for k in sorted(pages)))
        f.write('\n  },\n  "spreads": [\n')
        f.write(",\n".join("    "+json.dumps(s,separators=(",",":")) for s in sorted(spreads,key=lambda s:s["left"])))
        f.write("\n  ]\n}\n")
    temp.replace(output)
    print(f"Wrote {len(pages)} page masks and {len(spreads)} facing pairs to {output}")


def write_review(mask_file, review_file):
    template = (HERE/"src/page_mask_review.html").read_text(encoding="utf-8")
    media = os.path.relpath(HERE/"data/region-preview-media", review_file.resolve().parent)
    review = template.replace("__LOCAL_MEDIA__", json.dumps(media))
    review = review.replace("__MASK_DATA__", mask_file.read_text(encoding="utf-8").replace("<", r"\u003c"))
    review_file.parent.mkdir(parents=True, exist_ok=True)
    review_file.write_text(review, encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=Path.home()/"sommarioni-tif.zip")
    parser.add_argument("--media-dir", type=Path, help="Read the original JPEGs named by canvas UUID from this directory.")
    parser.add_argument("--output", type=Path, default=HERE/"src/page_masks.json")
    parser.add_argument("--review", type=Path, help="Also write a standalone HTML review of the spreads.")
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    build(args.archive, args.output, args.workers, args.media_dir)
    if args.review:
        write_review(args.output, args.review)
