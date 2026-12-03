"""Stage the annotated Sommarioni and full-resolution media for an isolated local operator import."""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import uuid
import zipfile
from collections import defaultdict
from pathlib import Path

import numpy as np
import rasterio
from PIL import Image
from shapely.geometry import LineString, Polygon
from timeatlas import RDECollection
from src.sommarioni_manifests import native_registry_canvases, transcription_text

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
REVIEW = ROOT/"data-venice/data-alignment/1808_Sommarioni/annotation_regions/review-full"
SLUG = "venice-1808-sommarioni-region-preview"
MAP = "venice-1808-map-region-preview"
NS = uuid.uuid5(uuid.NAMESPACE_URL, "https://timeatlas.eu/local-preview/"+SLUG)
CONTEXT = "http://iiif.io/api/presentation/3/context.json"
IMAGE_BASE = "http://localhost:8190/iiif/3"
MEDIA = HERE/"data/region-preview-media"


def ident(key):
    return str(uuid.uuid5(NS, str(key)))


def read(path):
    return json.loads(path.read_bytes())


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".partial")
    tmp.write_text(json.dumps(value,ensure_ascii=False,separators=(",",":")))
    tmp.replace(path)


def labels(text):
    return {"en":[text], "it":[text]}


def row_position(points, canvas):
    # Measure all rows at the same x so a sloping rule is compared at the same column.
    center = canvas["width"] / 2
    section = Polygon(points).intersection(LineString([(center, 0), (center, canvas["height"])]))
    if section.is_empty:
        # A map label can sit entirely on one side of the sheet.
        ys = [y for _, y in points]
        return (min(ys) + max(ys)) / 2
    return (section.bounds[1] + section.bounds[3]) / 2


def region(points, canvas):
    polygon = Polygon(points)
    w,h = canvas["width"],canvas["height"]
    assert polygon.is_valid and polygon.area > 0 and all(0<=x<=w and 0<=y<=h for x,y in points)
    x,y,right,bottom = map(int,polygon.bounds)
    path = "M"+" L".join(f"{a},{b}" for a,b in points)+" Z"
    return [{"type":"SvgSelector","value":f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}"><path d="{path}"/></svg>'},
            {"type":"FragmentSelector","conformsTo":"http://www.w3.org/TR/media-frags/","value":f"xywh=pixel:{x},{y},{right-x},{bottom-y}"}]


def paint(canvas, filename):
    cid = canvas["id"]
    service = f"{IMAGE_BASE}/{filename}"
    body = {"id":service+"/full/max/0/default.jpg","type":"Image","format":"image/jpeg",
            "height":canvas["height"],"width":canvas["width"],"service":[{"id":service,"type":"ImageService3","profile":"level2"}]}
    canvas["items"] = [{"id":ident(cid+"/painting-page"),"type":"AnnotationPage","items":[
        {"id":ident(cid+"/painting"),"type":"Annotation","motivation":"painting","target":cid,"body":body}]}]
    return {"id":service+"/full/250,/0/default.jpg","type":"Image","format":"image/jpeg"}


def sources(output, scans, maps):
    dataset = output/"datasets"/SLUG
    baseline = read(REVIEW/"corpus-seam-review/results.json")
    results = {r["uid"]:(p["canvas"], r["polygon"],r["status"]) for p in baseline for r in p["records"] if r["polygon"]}
    residual = read(REVIEW/"residual-audit/records.json")
    for r in residual:
        if r["polygon"]:
            assert r["uid"] not in results
            results[r["uid"]] = (r["observed_canvas"],r["polygon"],r["geometry"]+" · "+r["disposition"])
    assert len(results)==23659
    map_proofs = read(REVIEW/"residual-audit/map-evidence/index.json")
    media = MEDIA
    media.mkdir(parents=True,exist_ok=True)
    catalog = read(next((HERE/"iiif/collections").glob("*.json")))
    catalog["id"] = ident(catalog["id"])
    catalog["label"] = labels("Sommarioni di Venezia, 1808 · Register and map sources")
    ref = {}
    canvases = {}
    registry_items = []
    native = native_registry_canvases(HERE)
    with zipfile.ZipFile(scans) as zip_file:
        members = {"/".join(n.split("/")[-2:]):n for n in zip_file.namelist() if n.lower().endswith(".jpg")}
        for manifest in catalog["items"]:
            doc = read(HERE/"iiif/manifests"/(manifest["id"]+".json"))
            # The preview builds its map canvases from the cropped review TIFFs below.
            if doc["items"][0]["label"]["it"][0].startswith("maps/"):
                continue
            registry_items.append(manifest)
            doc["id"] = manifest["id"] = ident(doc["id"])
            doc.pop("behavior", None)
            doc.pop("viewingDirection", None)
            doc["items"] = [c for c in doc["items"] if c["label"]["it"][0] in native]
            for c in doc["items"]:
                old = c["id"]
                c["id"] = ident(old)
                c.pop("annotations",None)
                label = c["label"]["it"][0]
                c["width"], c["height"] = native[label]["size"]
                filename = old+".jpg"
                path = media/filename
                if not path.exists():
                    cache = REVIEW/"original-images"/filename
                    if cache.is_file():
                        os.link(cache,path)
                    else:
                        tmp = path.with_suffix(".partial")
                        with zip_file.open(members[label+".jpg"]) as src, tmp.open("wb") as dest:
                            shutil.copyfileobj(src,dest)
                        tmp.replace(path)
                with Image.open(path) as im:
                    assert im.size==(c["width"],c["height"]),(label,im.size,c["width"],c["height"])
                thumb = paint(c,filename)
                if c is doc["items"][0]:
                    manifest["thumbnail"] = doc["thumbnail"] = [thumb]
                ref[old] = label
                canvases[old] = c
            write(dataset/"iiif/manifests"/(doc["id"]+".json"),doc)
    catalog["items"] = registry_items
    map_doc = {"@context":CONTEXT,"id":ident("map-sheets"),"type":"Manifest",
               "label":labels("1808 cadastral map · sheets 5, 20 and 22"),"items":[]}
    for uid,s in sorted(map_proofs.items(),key=lambda kv:kv[1]["sheet"]):
        src = maps/s["source"]
        with src.open("rb") as f:
            assert hashlib.file_digest(f,"sha256").hexdigest()==s["source_sha256"]
        k = "map/"+str(s["sheet"])
        c = {"type":"Canvas","id":ident(k),"label":labels("Foglio "+str(s["sheet"])),
             "width":s["source_dimensions"][0],"height":s["source_dimensions"][1]}
        filename = f'sheet-{s["sheet"]:02}.jpg'
        with rasterio.open(src) as raster:
            if not (media/filename).is_file():
                a = raster.read([1,2,3])
                if a.dtype==np.uint16 and a.max()>255:
                    a=np.rint(a/257)
                tmp = media/(filename+".partial")
                Image.fromarray(a.clip(0,255).astype("uint8").transpose(1,2,0)).save(tmp,"JPEG",quality=94)
                tmp.replace(media/filename)
        with Image.open(media/filename) as im: assert im.size==(c["width"],c["height"])
        thumb=paint(c,filename)
        if not map_doc["items"]:map_doc["thumbnail"]=[thumb]
        canvases[k]=c
        x,y,w,h=s["xywh"]
        results[int(uid)]=(k,[[x,y],[x+w,y],[x+w,y+h],[x,y+h]],"Map label · "+s["reading"])
        ref[k]=c["label"]["en"][0]
        map_doc["items"].append(c)
    write(dataset/"iiif/manifests"/(map_doc["id"]+".json"),map_doc)
    catalog["items"].append({k:map_doc[k] for k in ["id","type","label","thumbnail"]})
    catalog["total"]=len(catalog["items"])
    write(dataset/"iiif/collections"/(catalog["id"]+".json"),catalog)
    notes={r["uid"]:r["note"] for r in residual if r["note"]}
    hs=read(HERE/"historical_records.json")
    assert len(results)==len(hs["rde_objects"])==23662
    pages=defaultdict(list)
    for hr in hs["rde_objects"]:
        md=hr["metadata"]
        uid=md["unique_id"]
        key,polygon,status=results[uid]
        c=canvases[key]
        hr["id"]=ident(hr["id"])
        hr["dataset"]=ident(hr["dataset"])
        hr["has_observations"]=[ident(s) for s in hr["has_observations"]]
        md["source_region_status"]=status
        md["source_region_page"]=ref[key]
        md["source_region_note"]=notes.get(uid)
        annotation = {"id":ident(f"source-annotation/{uid}"),"type":"Annotation","motivation":"commenting",
          "body":[{"type":"TextualBody","value":transcription_text(md) or str(uid),"format":"text/plain","language":"it"},
                  {"type":"rde:HistoricalRecord","id":hr["id"]}],
          "target":[{"type":"SpecificResource","source":c["id"],"selector":region(polygon,c)}]}
        pages[c["id"]].append((row_position(polygon, c), uid, annotation))
    for cid, rows in pages.items():
        # Shared inscriptions have identical selectors. Their numeric transcription IDs break the tie.
        items = [annotation for _, _, annotation in sorted(rows, key=lambda row: row[:2])]
        aid=ident("rows/"+cid)
        write(dataset/"annotations/annotation-pages"/(aid+".json"),{"@context":CONTEXT,"id":aid,"type":"AnnotationPage","items":items})
    write(dataset/"historical_records.json",hs)
    return {"records":len(results),"register_regions":23659,"map_regions":3,"annotation_pages":len(pages),"images":len(canvases)}


def resources(output):
    dataset=output/"datasets"/SLUG
    ds=read(HERE/"dataset.json")
    item=ds["rde_objects"][0]
    item["id"]=ident(item["id"])
    item["slug"]=SLUG
    for lang in item["name"]:
        item["name"][lang]=["Sommarioni 1808 · "+{"en":"Annotation review","fr":"Revue des annotations","it":"Revisione delle annotazioni","de":"Annotationsprüfung"}.get(lang,"Annotation review")]
    item["sources"]=list(map(ident,item["sources"]))
    item["has_areas"]=list(map(ident,item["has_areas"]))
    conf=item["configuration"];conf["display_thumbnail"]=True
    template=next(f for f in conf["metadata_field_config"] if f["id"]=="page_number")
    for key,label in [("source_region_page","Annotated source page"),("source_region_status","Source region evidence"),("source_region_note","Source reading note")]:
        conf["metadata_field_config"].append({**template,"id":key,"hidden":False,"display_label":labels(label)})
    write(dataset/"dataset.json",ds)
    obs=read(HERE/"observations.json")
    for o in obs["rde_objects"]:
        o["id"]=ident(o["id"]);o["historical_record"]=ident(o["historical_record"])
        o["has_geometries"]=list(map(ident,o["has_geometries"]))
        o["part_of_point_of_interest"]=True
    write(dataset/"observations.json",obs)
    for fn in ["city-venice-area","country-italy-area"]:
        a=read(ROOT/"rde/areas/data"/(fn+".json"));v=a["rde_objects"][0];v["id"]=ident(v["id"]);v["slug"]+="-sommarioni-region-preview"
        write(output/"areas"/(fn+".json"),a)
    for fn in ["map","layers","geometries"]:
        m=read(ROOT/"rde/maps/venice-1808-sommarioni"/(fn+".json"))
        for obj in m["rde_objects"]:
            obj["id"]=ident(obj["id"])
            if fn=="map":
                obj["slug"]=MAP
                obj["layers"]=list(map(ident,obj["layers"]));obj["areas"]=list(map(ident,obj["areas"]))
            elif fn=="layers":
                obj["slug"]+="-region-preview";obj["map"]=ident(obj["map"])
                for config in obj["layer_configurations"]:
                    if config.get("id"):
                        config["id"]=ident(config["id"])
            else:
                obj["part_of_layer"]=ident(obj["part_of_layer"])
                obj.pop("force_valid",None)
        write(output/"maps"/MAP/(fn+".json"),m)


def package_points(output):
    # Stage the shared PoI envelope at the cross-dataset scope. An envelope carrying
    # related_dataset_slugs in pois/ is excluded from both scans by the local importer.
    path = output/"pois/points_of_interest.json"
    envelope = read(path)
    envelope.pop("related_dataset_slugs",None)
    ids = {p["id"]:ident("point/"+p["id"]) for p in envelope["rde_objects"]}
    for p in envelope["rde_objects"]:
        p["id"] = ids[p["id"]]
    write(path,envelope)
    path = output/"datasets"/SLUG/"observations.json"
    observations = read(path)
    for row in observations["rde_objects"]:
        row["part_of_point_of_interest"] = ids[row["part_of_point_of_interest"]]
    write(path,observations)


def validate_package(output):
    dataset = output/"datasets"/SLUG
    pois = output/"pois"
    subprocess.run([sys.executable, "merge_obs.py", "--dataset-dir", str(dataset),
                    "--only-boolean-candidates", "--skip-height-enrichment", "--output-dir", str(pois)],
                   cwd=ROOT/"rde/pois", check=True)
    package_points(output)
    directories = [dataset, output/"maps"/MAP, output/"areas", pois]
    files = [f for directory in directories for f in sorted(directory.glob("*.json"))]
    subprocess.run([sys.executable, "validate_data.py", "--error_interrupt",
                    *[arg for f in files for arg in ("--file", str(f))]], cwd=ROOT/"validation", check=True)
    graph = RDECollection([r for d in directories for r in RDECollection.read_rde_from_files(str(d)).rdes])
    graph.validate_data()


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output",type=Path)
    parser.add_argument("--scans",type=Path,default=Path.home()/"sommarioni-tif.zip")
    parser.add_argument("--maps",type=Path,default=Path.home()/"sommarioni_qgis")
    opt=parser.parse_args()
    output=opt.output.resolve()
    resources(output)
    print(sources(output,opt.scans,opt.maps))
    validate_package(output)
