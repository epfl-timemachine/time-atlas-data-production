# Sommarioni register page masks

The mask lookup covers 1,631 full-resolution registry scans in eight volumes. A key such as `reg1/0016` identifies the photographed leaf. The `spreads` list links 801 pairs whose scans contain an overlapping strip of the same photograph. The other 29 scans are individual views, including covers, title sheets and end leaves. The cadastral map sheets belong to a separate series. [Mask lookup](src/page_masks.json) · [Open the local review](data/page-mask-review.html)

## Reading a mask

| Field | Meaning |
| --- | --- |
| `pages[page].polygon` | Ordered vertices of the visible leaf, in original scan pixels. The origin is the top left. Close the ring from the last point to the first. |
| `size`, `canvas`, `manifest`, `image_service` | Original width and height, TimeAtlas canvas and manifest IDs, and the source Image API service. |
| `bbox_xywh` | Smallest axis-aligned box enclosing the polygon, in `[x, y, width, height]` order. |
| `iiif_region`, `rotation` | A rectangle wholly inside the polygon and a clockwise rotation in degrees. The scans are upright, so the rotation is zero. |
| `position`, `facing_page` | Side or role of the leaf, plus its verified partner when there is one. |
| `spreads[].right_to_left_xy` | Add this translation to a right-scan point to draw it in the left scan’s coordinate system. Clip each page in its own coordinates before positioning it. |

**The book manifests** paint native-resolution JPEGs cropped to the leaf and masked in white outside its polygon. Both canvases in a pair share a vertical frame derived from their measured registration. Their horizontal bounds follow each leaf’s widest extent, so a curved binding can leave a narrow white margin. The producer translates each inscription into the displayed canvas coordinates, clips it to the visible paper and regenerates its thumbnail rectangle. The original-image entry polygons remain in the lookup.

The eight volume manifests specify `behavior: ["paged"]` and `viewingDirection: "left-to-right"`. Mirador opens the cover alone, then pairs successive canvases. Seven registers start with two successive photographed right leaves. Fourteen labeled white facing canvases reserve the vacant left sides. They have no transcription annotations. The cadastral sheets retain their individual map canvases. [IIIF Presentation API](https://iiif.io/api/presentation/3.0/#behavior) · [Mirador book grouping](https://github.com/ProjectMirador/mirador/blob/v3.4.3/src/lib/CanvasGroupings.js)

**For a rectangular Image API request**, join the four values of `iiif_region` with commas and use `{service}/{x,y,w,h}/{size}/0/default.jpg`. This crop deliberately gives up some paper at the edges. The standard Image API offers rectangular regions and rotation. A curved gutter or ragged edge requires the polygon clip or a masked derivative. The local Cantaloupe service uses `http://localhost:8190/iiif/3/{canvas}.jpg`; the public EPFL service returned HTTP 403 for a sample pixel-region request. [IIIF Image API regions](https://iiif.io/api/image/3.0/#41-region)

## How the outlines were made

The pipeline registers the repeated strip of each facing scan using normalized cross-correlation, verifies the match against the overlap pixels, then refines the translation on several patches. A local classifier initially located the binding from the paper shading and nearby printed rules. Difficult bindings and single scans received visual guide points. The saved guides give the horizontal position at nine heights. The builder refines the crease using local brightness gradients and a smooth path, segments the outer paper against the dark photographic background, and cuts both leaves at the shared crease. The covered boards include the front board and its visible spine where identifiable. Torn or stacked leaves and very faint folds still have approximate boundaries. [Gutter guides](src/page_gutter_guides.csv) · [Builder](build_page_masks.py)

To regenerate both the lookup and the review from the repository root, using the original JPEG archive:

```sh
source data-production-venv/bin/activate
python rde/datasets/venice-1808-sommarioni/build_page_masks.py \
  --archive "$HOME/sommarioni-tif.zip" \
  --review rde/datasets/venice-1808-sommarioni/data/page-mask-review.html
```

Alternatively, pass `--media-dir rde/datasets/venice-1808-sommarioni/data/region-preview-media` to read the extracted JPEGs named by canvas UUID. The builder requires OpenCV (`opencv-python-headless`), NumPy, Pillow and Shapely 2. Both modes use the native registry inventory and deterministic canvas IDs, including after the book manifests have been generated. The review opens directly in a browser and loads the original scans from the local preview media folder.

## Generating the Mirador volumes

Both dataset producers build the books. To regenerate only the IIIF assets from the existing historical records, start at the repository root:

```sh
source data-production-venv/bin/activate
cd rde/datasets/venice-1808-sommarioni
python produce_sommarioni_data_v2.py --iiif-only
```

Ingest the JSON in `iiif/collections/` and `iiif/manifests/` through the usual TimeAtlas workflow. The locally generated manifests use the existing Cantaloupe server at `http://localhost:8190/iiif/3`, backed by `data/region-preview-media/`. The generator reuses derivatives when the source image, mask and framing match. To deploy elsewhere, put the generated `book-*.jpg` files in the destination image service’s source directory and regenerate the manifest URLs with `SOMMARIONI_BOOK_IMAGE_SERVICE` set to its browser-accessible IIIF 3 base URL. `SOMMARIONI_BOOK_MEDIA_DIR` changes the derivative output directory. Native scans are read from `SOMMARIONI_SCAN_DIR` (JPEGs named by original canvas UUID) with a fallback to `SOMMARIONI_SCAN_ARCHIVE` (defaults to `~/sommarioni-tif.zip`).

## Checks on this export

Every polygon is valid and lies inside its native canvas. Every rectangular crop is inside its polygon and retains a median of 95.9% of the masked area. At 72 visually marked gutter positions on 24 scans across all eight volumes, the median horizontal difference was 8 native pixels and the 90th percentile was 31. In the adjoining masks, the two edges met to within half a native pixel at 90% of the 4,005 sampled heights. The outer edges received visual spot checks.

Of the 23,659 existing register entry polygons, 142 extend more than 5% of their area outside the leaf mask. The two largest discrepancies are thin, estimated bottom-row annotations on `reg1/0073` and `reg1/0088`, where the writing runs to the paper edge. Keep the original coordinates as the archival reference when drawing clipped annotations.
