"""Build the Sommarioni IIIF collection from the transcription's unique_id and source regions."""

import csv
import json
from collections import defaultdict
from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile

from shapely import total_bounds
from shapely.geometry import LineString, Polygon
from timeatlas.DocumentModel import Annotation, Collection, Document, Page, Selector, SelectorType
from timeatlas.RDEModel import MultiLingualValue, UUIDManager

from .sommarioni_book import prepare_books


IMAGE_SERVICE = "https://image-timemachine.epfl.ch/iiif/3"
ARCHIVE_TITLE = "Archivio di Stato di Venezia, Catasti, Censo Stabile, Sommarioni"


def transcription_text(metadata):
    """Render the transcribed register columns in the original producer's pipe-separated style."""
    def field(name):
        value = metadata.get(name)
        if isinstance(value, str):
            value = value.strip()
            return "" if value.casefold() == "nan" else value
        return str(value) if type(value) is int else ""

    owner = field("owner_transcription") or field("owner")
    # The producers supply this English display label when the manuscript owner is missing.
    if owner == "Unknown owner":
        owner = ""
    columns = (
        field("parcel_number"), field("sub_parcel_number"), owner, field("place"),
        field("house_number"), field("quality") or field("qualities"),
    )
    return " | ".join(value for value in columns if value)


class CanvasPolygon(Selector):
    """The SVG traces the inscription. The media fragment supplies its thumbnail crop."""

    def __init__(self, points, page, uid, leaf=None):
        self.width, self.height = page.width, page.height
        source_width, source_height = leaf.mask["size"] if leaf else (page.width, page.height)
        shape = Polygon(points)
        x, y, right, bottom = shape.bounds
        if (not shape.is_valid or shape.area <= 0 or
                not (0 <= x < right <= source_width and 0 <= y < bottom <= source_height)):
            raise ValueError(f"Invalid polygon for unique_id {uid} on {page.id}")
        if any(type(v) is not int for point in points for v in point):
            raise ValueError(f"Expected integer pixel coordinates for unique_id {uid}")
        # Compare sloping row polygons at the same column. An off-centre map
        # label uses its own vertical midpoint.
        center = source_width / 2
        section = shape.intersection(LineString([(center, 0), (center, source_height)]))
        bounds = shape.bounds if section.is_empty else section.bounds
        self.row_y = (bounds[1] + bounds[3]) / 2
        if leaf:
            ox, oy = leaf.origin
            if leaf.shape.covers(shape):
                points = [(a - ox, b - oy) for a, b in points]
            else:
                visible = leaf.shape.intersection(shape, grid_size=1)
                parts = [visible] if visible.geom_type == "Polygon" else getattr(visible, "geoms", ())
                polygons = [part for part in parts if part.geom_type == "Polygon" and part.area > 0]
                if not polygons:
                    raise ValueError(f"Entry {uid} does not intersect its page mask")
                points = [[(int(a) - ox, int(b) - oy) for a, b in part.exterior.coords[:-1]]
                          for part in polygons]
                x, y, right, bottom = total_bounds(polygons)
            x, y, right, bottom = x - ox, y - oy, right - ox, bottom - oy
        self.crop = tuple(map(int, (x, y, right - x, bottom - y)))
        super().__init__(SelectorType.SVG, points, page.id)

    def generate_selector_template(self):
        target = super().generate_selector_template()
        svg = target["selector"]
        svg["value"] = svg["value"].replace("<svg ", f'<svg viewBox="0 0 {self.width} {self.height}" ', 1)
        target["selector"] = [svg, {
            "type": "FragmentSelector",
            "conformsTo": "http://www.w3.org/TR/media-frags/",
            "value": "xywh=pixel:" + ",".join(map(str, self.crop)),
        }]
        return target


def source_documents(src, manager, slug, dimensions, *, include_maps=True):
    volumes = defaultdict(list)
    pages = {}
    for kind, filename in (("registry", "imgs_width_height_format.csv"),
                           ("cadastral_maps", "maps_width_height_format.csv")):
        if kind == "cadastral_maps" and not include_maps:
            continue
        with (src / filename).open(encoding="utf-8", newline="") as stream:
            for index, row in enumerate(csv.DictReader(stream)):
                stem = Path(row["filename"]).with_suffix("").as_posix()
                if kind == "registry":
                    label = stem
                    volume = stem.split("/")[0]
                    seed = index  # Original registry canvas IDs use the image inventory row index.
                else:
                    label = f"maps/{stem}"
                    volume = kind
                    seed = stem
                manifest_id = manager._generate_uuid(f"manifest_{slug}_{volume}")
                page = Page(
                    id=manager._generate_uuid(f"{slug}_{manifest_id}_{seed}"),
                    label=MultiLingualValue({"it": [label]}), format=row["media_type"],
                    range_idx=index, width=int(row["width"]), height=int(row["height"]),
                    object_ref=f"venice/sommarioni/{kind}/{row['filename']}",
                )
                if label in pages:
                    raise ValueError(f"Duplicate page in the image inventory: {label}")
                pages[label] = page
                volumes[volume].append(page)

    for label, size in dimensions.items():
        page = pages.get(label)
        if page is None or size != [page.width, page.height]:
            raise ValueError(f"Region canvas {label} ({size}) does not match the image inventory")
    documents = []
    for volume in sorted(volumes, key=lambda key: (key == "cadastral_maps", key)):
        title = "Catasto napoleonico di Venezia, mappe catastali" if volume == "cadastral_maps" else f"{ARCHIVE_TITLE}, {volume}"
        documents.append(Document(
            id=manager._generate_uuid(f"manifest_{slug}_{volume}"),
            label=MultiLingualValue({lang: [title] for lang in ("en", "fr", "it")}),
            items=volumes[volume],
        ))
    return documents, pages


def native_registry_canvases(dataset_dir):
    """Read archival canvas identifiers, image services and dimensions before any display crop."""
    config = json.loads((dataset_dir / "dataproduction_config.json").read_bytes())
    docs, _ = source_documents(dataset_dir / "src", UUIDManager(config["UUID_NAMESPACE"]),
                               config["DATASET_CONFIGURATION"]["slug"], {}, include_maps=False)
    return {page.label.values["it"][0]: dict(canvas=page.id, manifest=doc.id,
                image_service=page.image_body(IMAGE_SERVICE)["service"][0]["id"],
                size=[page.width, page.height]) for doc in docs for page in doc.items}


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as stream:
        tmp = Path(stream.name)
        try:
            json.dump(value, stream, indent=2, ensure_ascii=False)
            stream.close()
            tmp.chmod(0o644)
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def write_manifests(dataset_dir, manager, slug, records):
    """Join (historical record UUID, metadata) pairs to polygons using source IDs only."""
    src = dataset_dir / "src"
    with (src / "entry_regions.json").open(encoding="utf-8") as stream:
        lookup = json.load(stream)
    regions = lookup["entries"]
    documents, pages = source_documents(src, manager, slug, lookup["pages"])
    leaves = prepare_books(dataset_dir, documents, pages, manager)
    rows = defaultdict(list)
    seen = set()
    for hr_id, metadata in records:
        uid = metadata["unique_id"]
        key = str(uid)
        if key in seen:
            raise ValueError(f"Duplicate transcription unique_id {uid}")
        seen.add(key)
        region = regions.get(key)
        selector = None
        if region is not None:
            label = region["page"]
            if label not in lookup["pages"]:
                raise ValueError(f"Missing canvas dimensions for unique_id {uid} on {label}")
            page = pages[label]
            selector = CanvasPolygon(region["polygon"], page, uid, leaves.get(label))
        else:
            # New transcriptions can still have a page link before they acquire a region.
            page = pages.get(metadata.get("page_number"))
            if page is None:
                continue
        display = transcription_text(metadata)
        if selector and not display:
            display = str(uid)
        annotation = Annotation(
            id=manager._generate_uuid(f"annotation_{page.id}_{hr_id}"),
            lang="it" if display else None, value=escape(display, quote=False) or None,
            hr_id=hr_id, selector=selector,
        )
        rows[page.id].append((selector.row_y if selector else float("inf"), int(uid), annotation))
    unknown = regions.keys() - seen
    if unknown:
        raise ValueError(f"{len(unknown)} region IDs absent from the transcription, including {min(unknown)}")
    if seen - regions.keys():
        print(f"{len(seen - regions.keys())} transcription entries have no polygon in the lookup.")

    for page in pages.values():
        if page.id in rows:
            page.annotations = [r[2] for r in sorted(rows[page.id], key=lambda r: r[:2])]
    for doc in documents:
        manifest = doc.to_iiif(manager, IMAGE_SERVICE)
        if doc.items[0].label.values["it"][0] in leaves:
            manifest.update(behavior=["paged"], viewingDirection="left-to-right")
        write_json(dataset_dir / "iiif/manifests" / f"{doc.id}.json", manifest)
    collection = Collection(
        id=manager._generate_uuid(f"collection_{slug}"),
        label=MultiLingualValue({lang: [ARCHIVE_TITLE] for lang in ("en", "fr", "it")}),
        items=documents,
    )
    write_json(dataset_dir / "iiif/collections" / f"{collection.id}.json", collection.to_iiif(IMAGE_SERVICE))
    return collection.id, len(rows)
