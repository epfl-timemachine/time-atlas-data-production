# How the 1808 Sommarioni entries were matched to the scans

Each polygon outlines the writing for one transcribed entry in Venice’s 1808 land registers. The handwritten parcel and subparcel numbers identify where the entry starts. The printed table and the space between entries show how far the outline should extend. Recognition ran locally, without an external language model.

```mermaid
flowchart LR
    S["Scan"] --> N["Read number columns"]
    N --> A["Align entries in order"]
    T["Transcribed entries"] --> A
    A --> P["Trace row edges"]
    P --> I["IIIF polygon"]
```

1. **Straighten the table.** On the reduced IIIF image, OpenCV follows the printed vertical rules down the page and measures the slope of horizontal rules at several heights. This lets the pipeline straighten the columns even where the page bends. On the original high-resolution JPEG, it suppresses the printed lines and crops the handwriting in the parcel and subparcel columns.

2. **Match numbers in sequence.** An initial pass uses Tesseract. A small digit reader trained on previously located Sommarioni rows then reads the cropped numbers before seeing the expected sequence. Dynamic programming aligns those readings with the ordered transcription. It can skip an extra mark or leave a record unmatched, so one missed number need not shift the rest of the page. When the clerk writes a parcel number only once, the subparcel numbers can anchor the following rows.

3. **Trace the whole entry.** Starting at the matched number, the pipeline looks across the text columns for gaps above and below the writing and follows the table’s outer edges. This accommodates an owner or description spanning several lines. A single missing entry between two located rows can inherit the lower edge of the row above and the upper edge of the row below. Parcel **1145** on **reg1/0098** is a reviewed example. Such polygons are marked `extrapolated`.

4. **Resolve difficult cases and export.** A broken sequence prompts a search of neighboring pages. For ambiguous digits or lettered parcels, visual inspection uses the owner, house number and property description to identify the inscription. The dataset stores each polygon in original-image pixels under the transcription’s `unique_id`. The producer writes an IIIF `SvgSelector` for the outline and a rectangular selector for thumbnails. [Saved polygons](src/entry_regions.json) · [Manifest producer](src/sommarioni_manifests.py)

**Coverage.** The export links 23,659 entries to register rows and three to labels on cadastral maps. The lookup retains the evidence status, including 508 extrapolated polygons. Coverage counts entries with a location. Estimated boundaries, particularly around multiline writing, can still need review. [Recognition pipeline](../../../data-venice/data-alignment/1808_Sommarioni/annotation_regions/README.md) · [Review findings](../../../data-venice/data-alignment/1808_Sommarioni/annotation_regions/review-full/residual-audit/findings.md)
