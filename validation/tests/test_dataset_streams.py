import json
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from utils.export_dataset_streams import batches, current_dataset, shared_index, write_package
from utils.prepare_data_for_upload import copy_file, should_include_file
from validation.validate_data import validate_iiif_file_and_report


def save(folder, filename, kind, *objects):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / filename
    path.write_text(json.dumps({
        "type_in_file": [kind], "name": path.stem, "creation_time": "2026-01-01",
        "rde_objects": [dict(rde_type=kind, **fields) for fields in objects],
    }), encoding="utf-8")
    return path


class DatasetStreamsTests(unittest.TestCase):
    def test_dataset_and_map_exports_use_current_fields(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "rde"
            folder = root / "datasets" / "sample"
            metadata = [{"label": {"en": ["Parcel size"]}, "value": {"en": ["18 m²"]}}]
            ds = save(folder, "dataset.json", "dataset", {
                "id": "d", "slug": "sample", "metadata": metadata, "obsolete_link": ["x"],
            })
            extent = [1, 2, 3, 4]
            map_file = save(root / "maps" / "sample", "map.json", "map", {
                "id": "m", "layers": [], "extent": extent, "obsolete_link": ["x"],
            })
            retired = save(root / "retired" / "data", "x.json", "retired", {"id": "x"})
            self.assertFalse(should_include_file(retired, root))
            package, _, _ = write_package(folder, root / "streams", shared_index(root), current_dataset(folder))
            envelopes = [json.loads(line) for line in package.read_text().splitlines()]
            staged = Path(tmp) / "staged"
            for envelope, path in zip(envelopes, (ds, map_file), strict=True):
                self.assertTrue(should_include_file(path, root))
                self.assertTrue(copy_file(path, staged, root))
                copied = json.loads((staged / path.relative_to(root.parent)).read_bytes())
                self.assertEqual(copied["rde_objects"], envelope["rde_objects"])
                self.assertNotIn("obsolete_link", envelope["rde_objects"][0])
            self.assertEqual(envelopes[0]["rde_objects"][0]["metadata"], metadata)
            self.assertEqual(envelopes[1]["rde_objects"][0]["extent"], extent)

    def test_complete_shards_and_shared_geometry_survive_packaging(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "datasets" / "sample"
            save(folder, "datasets.json", "dataset", {"id": "d", "slug": "sample"})
            for i in range(1, 12):
                save(folder, f"historical_records_[{i}].json", "historical_record",
                     {"id": f"h{i}", "dataset": "d", "has_observations": ["o"] if i == 1 else []})
            observation = {"id": "o", "historical_record": "h1", "has_geometries": ["g1"],
                           "part_of_point_of_interest": None}
            save(folder, "observations.json", "observation", observation)
            save(root / "maps" / "sample", "geometries.json", "geometry", {"id": "g1"}, {"id": "g2"})
            for legacy_folder in (folder, root / "pois"):
                old_points = save(legacy_folder, "points_of_interest.json", "point_of_interest", {"id": "old"})
                self.assertFalse(should_include_file(old_points, root))
            index = shared_index(root)
            dataset = current_dataset(folder)
            path, counts, external = write_package(folder, root / "streams", index, dataset)
            self.assertEqual(dict(counts), dict(dataset=1, historical_record=11, observation=1, geometry=2))
            self.assertEqual(external, {})
            package = path.read_bytes()
            envelopes = [json.loads(line) for line in package.splitlines()]
            self.assertEqual([e["rde_objects"][0]["id"] for e in envelopes[1:12]],
                             [f"h{i}" for i in range(1, 12)])
            self.assertEqual(envelopes[1]["related_dataset_slugs"], ["sample"])
            for participation in (True, False, "legacy-uuid", None):
                save(folder, "observations.json", "observation",
                     dict(observation, part_of_point_of_interest=participation))
                path, counts, external = write_package(folder, root / "streams", index, dataset)
                self.assertEqual(external, {})
                self.assertNotIn("point_of_interest", counts)
                objects = [obj for line in path.read_text().splitlines()
                           for obj in json.loads(line)["rde_objects"] if obj["rde_type"] == "observation"]
                self.assertEqual(objects, [dict(observation, rde_type="observation", part_of_point_of_interest=participation)])
            package = path.read_bytes()
            for invalid in (dict(observation, part_of_point_of_interest=1),
                            {k: v for k, v in observation.items() if k != "part_of_point_of_interest"},
                            dict(observation, historical_record="missing")):
                save(folder, "observations.json", "observation", invalid)
                with self.assertRaises(ValueError):
                    write_package(folder, root / "streams", index, dataset)
                self.assertEqual(path.read_bytes(), package)

    def test_shard_gaps_and_unrepresented_geometry_are_errors(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            save(root, "observations_2.json", "observation", {"id": "o"})
            with self.assertRaisesRegex(ValueError, "incomplete"):
                batches(root, "observations")
            folder = root / "maps" / "sample"
            save(folder, "geometries.json", "geometry", {"id": "current"})
            save(folder, "geometries_[1].json", "geometry", {"id": "missing"})
            with self.assertRaisesRegex(ValueError, "missing from"):
                shared_index(root)

    def test_iiif_jsonl_reports_both_malformed_and_schema_invalid_lines(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "manifests.jsonl"
            valid = {"id": "local-id", "type": "Manifest", "label": {"en": ["Volume"]}, "items": []}
            path.write_text(json.dumps(valid) + "\n", encoding="utf-8")
            self.assertTrue(validate_iiif_file_and_report(path))
            with path.open("a", encoding="utf-8") as stream:
                stream.write("broken\n{}\n")
            messages = StringIO()
            with redirect_stdout(messages):
                self.assertFalse(validate_iiif_file_and_report(path))
            self.assertIn(f"{path}:2", messages.getvalue())
            self.assertIn(f"{path}:3", messages.getvalue())
