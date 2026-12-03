"""Prepare the masked page images and reading order used by the Sommarioni book manifests."""
import hashlib
import io
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from zipfile import ZipFile

from PIL import Image, ImageDraw
from shapely import prepare
from shapely.geometry import Polygon, box
from timeatlas.DocumentModel import Page
from timeatlas.RDEModel import MultiLingualValue


@dataclass
class Leaf:
    mask: dict
    shape: Polygon
    origin: tuple[int, int]
    size: tuple[int, int]


def book_layout(lookup, documents):
    """Use one vertical frame per registered pair so its ruled rows line up in book view."""
    vertical_frames = {}
    partners = {}
    for spread in lookup["spreads"]:
        left, right = spread["left"], spread["right"]
        for label, mate in ((left, right), (right, left)):
            if label in partners or lookup["pages"][label]["facing_page"] != mate:
                raise ValueError(f"Inconsistent spread for {label}")
            partners[label] = mate
        if (lookup["pages"][left]["position"], lookup["pages"][right]["position"]) != ("left", "right"):
            raise ValueError(f"Reversed spread {left} / {right}")
        dy = round(spread["right_to_left_xy"][1])
        _, ly, _, lh = lookup["pages"][left]["bbox_xywh"]
        _, ry, _, rh = lookup["pages"][right]["bbox_xywh"]
        top = min(ly, ry + dy)
        height = max(ly + lh, ry + dy + rh) - top
        vertical_frames[left] = (top, height)
        vertical_frames[right] = (top - dy, height)

    result = {}
    for doc in documents:
        for page in doc.items:
            label = page.label.values["it"][0]
            if label.startswith("maps/"):
                continue
            mask = lookup["pages"][label]
            if (mask["canvas"] != page.id or mask["manifest"] != doc.id or
                    mask["size"] != [page.width, page.height] or mask["rotation"] != 0 or
                    mask["facing_page"] != partners.get(label)):
                raise ValueError(f"Page mask does not match the source inventory for {label}")
            shape = Polygon(mask["polygon"])
            x, y, w, h = mask["bbox_xywh"]
            if (not shape.is_valid or shape.bounds != (x, y, x+w, y+h) or
                    not box(0, 0, page.width, page.height).covers(shape)):
                raise ValueError(f"Invalid source mask on {label}")
            prepare(shape)
            top, height = vertical_frames.get(label, (y, h))
            result[label] = Leaf(mask, shape, (x, top), (w, height))
    if result.keys() != lookup["pages"].keys():
        raise ValueError("Registry and mask inventories differ")
    return result


def save_jpeg(image, path):
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            image.save(stream, format="JPEG", quality=92, subsampling=1)
            stream.close()
            temporary.chmod(0o644)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def set_service(page, base, name):
    service = f"{base}/{name}"
    page.image_service_url = service
    page.image_url = f"{service}/full/max/0/default.jpg"
    page.thumbnail_url = f"{service}/full/300,/0/default.jpg"


def prepare_books(dataset_dir, documents, pages, manager):
    lookup = json.loads((dataset_dir / "src/page_masks.json").read_bytes())
    leaves = book_layout(lookup, documents)
    media = dataset_dir / "data/region-preview-media"
    originals = Path(os.environ.get("SOMMARIONI_SCAN_DIR", media))
    destination = Path(os.environ.get("SOMMARIONI_BOOK_MEDIA_DIR", media))
    service = os.environ.get("SOMMARIONI_BOOK_IMAGE_SERVICE", "http://localhost:8190/iiif/3").rstrip("/")
    destination.mkdir(parents=True, exist_ok=True)

    with ExitStack() as stack:
        missing = [key for key in leaves if not (originals / f"{pages[key].id}.jpg").is_file()]
        archive, members = None, {}
        if missing:
            path = Path(os.environ.get("SOMMARIONI_SCAN_ARCHIVE", Path.home() / "sommarioni-tif.zip"))
            if not path.is_file():
                raise FileNotFoundError(f"Missing {len(missing)} native JPEGs in {originals} and no archive at {path}")
            archive = stack.enter_context(ZipFile(path))
            for name in archive.namelist():
                key = "/".join(Path(name).with_suffix("").parts[-2:])
                if name.lower().endswith(".jpg") and key in leaves:
                    if key in members:
                        raise ValueError(f"Duplicate scan in archive for {key}")
                    members[key] = name

        read_lock = Lock()

        def render(label):
            leaf, page = leaves[label], pages[label]
            path = originals / f"{page.id}.jpg"
            if path.is_file():
                source = path.read_bytes()
            else:
                with read_lock:
                    source = archive.read(members[label])
            digest = hashlib.sha256(source)
            digest.update(json.dumps(["leaf-jpeg-v1", leaf.origin, leaf.size, leaf.mask["polygon"]]).encode())
            name = f"book-{page.id}-{digest.hexdigest()[:16]}.jpg"
            target = destination / name
            if not target.is_file():
                x, y = leaf.origin
                w, h = leaf.size
                with Image.open(io.BytesIO(source)) as original:
                    if list(original.size) != leaf.mask["size"]:
                        raise ValueError(f"Wrong source scan dimensions for {label}")
                    cropped = original.crop((x, y, x+w, y+h)).convert("RGB")
                alpha = Image.new("L", leaf.size, 0)
                ImageDraw.Draw(alpha).polygon([(u-x, v-y) for u, v in leaf.mask["polygon"]], fill=255)
                paper = Image.new("RGB", leaf.size, "white")
                paper.paste(cropped, mask=alpha)
                save_jpeg(paper, target)
            page.width, page.height = leaf.size
            set_service(page, service, name)

        with ThreadPoolExecutor(max_workers=3) as pool:
            for _ in pool.map(render, leaves):
                pass

    for doc in documents:
        if doc.items[0].label.values["it"][0] not in leaves:
            continue
        ordered = []
        source_pages = sorted(doc.items, key=lambda page: page.label.values["it"][0])
        for page in source_pages:
            label = page.label.values["it"][0]
            mask = leaves[label].mask
            # Mirador shows the cover alone, then pairs consecutive canvases. Two
            # successive right leaves each need an explicit, unphotographed left side.
            if mask["facing_page"] is None and mask["position"] in ("title", "right"):
                if len(ordered) % 2 != 1:
                    raise ValueError(f"Unexpected opening before {label}")
                name = f"book-blank-{page.width}x{page.height}.jpg"
                if not (destination / name).is_file():
                    save_jpeg(Image.new("RGB", (page.width, page.height), "white"), destination / name)
                blank = Page(id=manager._generate_uuid(f"unphotographed-left-{page.id}"),
                             label=MultiLingualValue({"it":["Pagina a fronte non fotografata"],
                                                      "en":["Facing page not photographed"]}),
                             format="image/jpeg", range_idx=page.range_idx, width=page.width,
                             height=page.height, object_ref=name)
                set_service(blank, service, name)
                ordered.append(blank)
            if mask["facing_page"] and mask["position"] == "right":
                if len(ordered) % 2 != 0 or ordered[-1].id != pages[mask["facing_page"]].id:
                    raise ValueError(f"Book opening disagrees with measured spread for {label}")
            ordered.append(page)
        doc.items = ordered
    return leaves
