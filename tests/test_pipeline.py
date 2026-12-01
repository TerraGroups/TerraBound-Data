import bz2
from contextlib import closing
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from shapely.geometry import shape
from shapely.ops import unary_union

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
sys.path.insert(0, str(ROOT / "i18n"))
sys.path.insert(0, str(ROOT))
import downloader
import stitcher
import adapters
import hierarchy_manager
import i18n_builder
import fetch_concordance_i18n
from geojson_stream import features as geojson_features


def polygon(x=0, size=1):
    return {"type": "Polygon", "coordinates": [[[x,0],[x+size,0],[x+size,size],[x,size],[x,0]]]}


def wof_record(identity, placetype="county"):
    return {"type":"Feature","properties":{"wof:id":identity,"wof:placetype":placetype,
        "wof:name":f"Name {identity}","iso:country":"FR","wof:hierarchy":[{"region_id":77}],
        "name:fra_x_preferred":[f"Nom {identity}"]},"geometry":polygon()}


class PipelineTests(unittest.TestCase):
    def test_policy_overlap_is_rejected_before_replacing_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/"old.geojson"
            path.write_bytes(b"old good package")
            record={"type":"Feature","properties":{"stable_id":"overlap","adm0":{"code":"FR"}},"geometry":polygon()}
            records=stitcher.exclude_policy_overlaps([record],stitcher.shape(polygon()))
            with self.assertRaisesRegex(ValueError,"policy coverage"):
                stitcher.write_stitched(path,records)
            self.assertEqual(path.read_bytes(),b"old good package")

    def test_geojson_stream_handles_chunk_boundaries_and_rejects_trailing_data(self):
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/"collection.geojson"
            record=wof_record(1)
            record["properties"]["large_name"]="测试"*40000
            collection={"metadata":{"number":123456},"type":"FeatureCollection","features":[record,wof_record(2)]}
            path.write_text(json.dumps(collection,ensure_ascii=False),encoding="utf-8")
            self.assertEqual([f["properties"]["wof:id"] for f in geojson_features(path)],[1,2])
            with path.open("a",encoding="utf-8") as output:
                output.write("trailing")
            with self.assertRaises(ValueError):
                list(geojson_features(path))

    def test_tar_whitespace_compression_and_sqlite_preserve_entity_set(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            records = [wof_record(77,"region"),wof_record(1),wof_record(2)]
            expected = None
            for suffix, mode in [(".tar","w"),(".tar.bz2","w:bz2")]:
                path = root / ("source" + suffix)
                with tarfile.open(path,mode) as archive:
                    for i, record in enumerate(records):
                        raw=json.dumps(record,separators=(",", " :\t" if i%2 else ":")).encode()
                        member=tarfile.TarInfo(f"{i}.geojson")
                        member.size=len(raw)
                        archive.addfile(member,io.BytesIO(raw))
                results=list(stitcher.stream_wof_tar_archive(path,set()))
                identities={f["properties"]["stable_id"] for f in results}
                self.assertEqual(identities,{"wof_1","wof_2"})
                self.assertEqual(results[0]["properties"]["adm1"]["name"]["en"],"Name 77")
                self.assertIsNone(results[0]["properties"]["adm2"])
                expected=identities
            db=root/"source.db"
            with closing(sqlite3.connect(db)) as connection:
                connection.execute("CREATE TABLE geojson(id INTEGER, body TEXT, is_alt INTEGER)")
                connection.executemany("INSERT INTO geojson VALUES(?,?,0)",[(i,json.dumps(r)) for i,r in enumerate(records)])
                connection.commit()
            self.assertEqual({f["properties"]["stable_id"] for f in stitcher.stream_wof_tar_archive(db,set())},expected)

    def test_missing_parent_and_ambiguous_hierarchy_are_errors(self):
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/"data.db"
            with closing(sqlite3.connect(path)) as connection:
                connection.execute("CREATE TABLE geojson(id INTEGER, body TEXT)")
                connection.execute("INSERT INTO geojson VALUES(1,?)",(json.dumps(wof_record(1)),))
                connection.commit()
            with self.assertRaisesRegex(ValueError,"parent"):
                list(stitcher.stream_wof_tar_archive(path,set()))

    def test_quantization_rejects_collapse_and_never_promotes_holes(self):
        with self.assertRaises(ValueError):
            stitcher.quantize_geometry(polygon(size=0.000001),5)
        invalid={"type":"Polygon","coordinates":[[[0,0],[0,0],[0,0]],polygon()["coordinates"][0]]}
        with self.assertRaises(ValueError):
            stitcher.quantize_geometry(invalid)
        with self.assertRaises(ValueError):
            stitcher.quantize_geometry({"type":"Polygon","coordinates":[[[179,0],[-179,0],[-179,1],[179,0]]]})

    def test_required_source_failure_preserves_existing_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            destination=Path(temporary)/"current.geojson"
            destination.write_bytes(b"old valid package")
            def failure():
                raise RuntimeError("injected source failure")
                yield
            with self.assertRaises(RuntimeError):
                stitcher.write_stitched(destination,failure())
            self.assertEqual(destination.read_bytes(),b"old valid package")
            with self.assertRaises(FileNotFoundError):
                stitcher.load_custom_overlays(temporary, {
                    "custom_overlays": [{
                        "id": "missing_overlay",
                        "country_code": "FR",
                        "layers": {"district": "missing.geojson"},
                    }]
                })
            self.assertEqual(list(Path(temporary).iterdir()),[destination])

    def test_generic_custom_overlay_with_wof_enrichment_and_adapters(self):
        # Verify generic adapter auto-discovery
        self.assertEqual(adapters.get_adapter("default").name, "default")
        self.assertEqual(adapters.get_adapter("china_gb2260").name, "china_gb2260")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "custom").mkdir()

            # Generic country GeoJSON (no parent_code field -> test spatial_join + WOF enrichment)
            (root / "custom/provinces.geojson").write_text(json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {"adm_code": "P10", "adm_name": "Kanto"},
                    "geometry": polygon(x=0, size=10),
                }],
            }), encoding="utf-8")
            (root / "custom/districts.geojson").write_text(json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {"adm_code": "D101", "adm_name": "Shibuya"},
                    "geometry": polygon(x=1, size=2),
                }],
            }), encoding="utf-8")

            cfg = {
                "custom_overlays": [{
                    "id": "jp_custom",
                    "country_code": "JP",
                    "country_name": {"zh": "日本", "en": "Japan"},
                    "code_scheme": "jis",
                    "source_prefix": "mlit",
                    "stable_id_prefix": "JP_",
                    "adapter": "default",
                    "layers": {
                        "province": "custom/provinces.geojson",
                        "district": "custom/districts.geojson",
                    },
                    "fields": {"code": "adm_code", "name": "adm_name", "name_lang": "en"},
                    "hierarchy_strategy": {"type": "spatial_join"},
                }]
            }

            # Build WOF enrichment index containing JP records that would be excluded geometrically
            enrichment = stitcher.WofEnrichmentIndex()
            enrichment.add_wof_record({
                "type": "Feature",
                "properties": {
                    "wof:id": 85632429, "wof:placetype": "country", "iso:country": "JP",
                    "wof:name": "Japan", "name:jpn_x_preferred": ["日本"],
                    "wof:concordances": {"wd:id": "Q17", "gn:id": 1861060},
                },
                "geometry": polygon(x=0, size=10),
            })
            enrichment.add_wof_record({
                "type": "Feature",
                "properties": {
                    "wof:id": 1001, "wof:placetype": "region", "iso:country": "JP",
                    "wof:name": "Kanto", "name:jpn_x_preferred": ["関東"],
                    "wof:concordances": {"wd:id": "Q132480"},
                },
                "geometry": polygon(x=0, size=10),
            })
            enrichment.add_wof_record({
                "type": "Feature",
                "properties": {
                    "wof:id": 1002, "wof:placetype": "county", "iso:country": "JP",
                    "wof:name": "Shibuya-ku", "name:jpn_x_preferred": ["渋谷区"],
                    "wof:concordances": {"wd:id": "Q193638", "gn:id": 1852580},
                },
                "geometry": polygon(x=1, size=2),
            })

            features = stitcher.load_custom_overlays(root, cfg, enrichment=enrichment)
            self.assertEqual(len(features), 1)
            props = features[0]["properties"]
            self.assertEqual(props["stable_id"], "JP_D101")
            self.assertEqual(props["adm1"]["code"], "P10")
            self.assertEqual(props["adm0"]["names"]["ja"], "日本")
            self.assertEqual(props["adm1"]["names"]["ja"], "関東")
            self.assertEqual(props["names"]["ja"], "渋谷区")
            self.assertEqual(props["concordances"], {"wd": "Q193638", "gn": 1852580})

    def test_dictionary_keys_parents_and_byte_hashes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            (root/"data").mkdir()
            feature=json.loads((ROOT/"data/sample/sample.geojson").read_text(encoding="utf-8"))["features"][0]
            feature["properties"]["names"]={"fr":"Arrondissement"}
            source=root/"data/stitched_global_l2.geojson"
            # All whitespace forms, including a one-line FeatureCollection, are valid.
            source.write_text(json.dumps({"type":"FeatureCollection","features":[feature]}),encoding="utf-8")
            output=root/"packs"
            i18n_builder.build_split_i18n_packs(root,output)
            manifest=json.loads((output/"manifest.json").read_text(encoding="utf-8"))
            for entry in manifest["languages"].values():
                raw=(output/entry["file"]).read_bytes()
                self.assertEqual(hashlib.sha256(raw).hexdigest(),entry["sha256"])
            pack=json.loads((output/"fr.json").read_text(encoding="utf-8"))
            self.assertEqual(pack["adm0"]["COUNTRY_FR"]["adm3"]["sample_district"]["name"],"Arrondissement")
            self.assertEqual(pack["adm0"]["COUNTRY_FR"]["name"],"France")
            self.assertNotIn("provenance",pack)
            self.assertEqual(pack["identity_schema"],1)
            with self.assertRaises(FileExistsError):
                i18n_builder.build_split_i18n_packs(root,output)

    def test_i18n_four_tier_priority_and_offline_geonames_config(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "data").mkdir()
            cfg_path = root / "i18n_config.json"
            cfg_path.write_text(json.dumps({
                "languages": [
                    {"code": "ja", "wikidata": ["ja"], "geonames": ["ja"]},
                    {"code": "de", "wikidata": ["de"], "geonames": ["de"]},
                ]
            }), encoding="utf-8")

            alt_txt = root / "alternateNamesV2.txt"
            alt_txt.write_text(
                "1\t2988507\tja\tパリ\t1\t0\t0\t0\t\t\n"
                "2\t2988507\tde\tParisAlt\t0\t0\t0\t0\t\t\n",
                encoding="utf-8",
            )
            offline = fetch_concordance_i18n.load_geonames_alternate_names(
                alt_txt, {"2988507"}, json.loads(cfg_path.read_text(encoding="utf-8"))["languages"]
            )
            self.assertEqual(offline["2988507"]["ja"], {"value": "パリ", "source": "geonames"})

            conc_path = root / "concordances.json"
            conc_db = offline.copy()
            conc_db["Q90"] = {"de": {"value": "Paris 3 DE", "source": "wikidata"}}
            conc_path.write_text(json.dumps(conc_db), encoding="utf-8")

            f_wof = {
                "type": "Feature",
                "properties": {
                    "schema_version": 1, "stable_id": "d_wof", "source_id": "wof:1",
                    "adm0": {"stable_id": "C_FR", "code_scheme": "iso3166-1", "code": "FR", "name": {"zh": "法国", "en": "France"}},
                    "adm1": None, "adm2": None,
                    "adm3": {"stable_id": "d_wof", "code_scheme": "wof", "code": "1", "name": {"zh": "巴黎", "en": "Paris", "local": "Ville de Paris"}},
                    "names": {"ja": "パリ(WOF)"}, "concordances": {"gn": 2988507, "wd": "Q90"},
                },
                "geometry": polygon(),
            }
            f_gn = {
                "type": "Feature",
                "properties": {
                    "schema_version": 1, "stable_id": "d_gn", "source_id": "wof:2",
                    "adm0": {"stable_id": "C_FR", "code_scheme": "iso3166-1", "code": "FR", "name": {"zh": "法国", "en": "France"}},
                    "adm1": None, "adm2": None,
                    "adm3": {"stable_id": "d_gn", "code_scheme": "wof", "code": "2", "name": {"zh": "巴黎2", "en": "Paris 2", "local": "Local2"}},
                    "names": {}, "concordances": {"gn": 2988507},
                },
                "geometry": polygon(x=2),
            }
            f_wd = {
                "type": "Feature",
                "properties": {
                    "schema_version": 1, "stable_id": "d_wd", "source_id": "wof:3",
                    "adm0": {"stable_id": "C_FR", "code_scheme": "iso3166-1", "code": "FR", "name": {"zh": "法国", "en": "France"}},
                    "adm1": None, "adm2": None,
                    "adm3": {"stable_id": "d_wd", "code_scheme": "wof", "code": "3", "name": {"zh": "巴黎3", "en": "Paris 3", "local": "Local3"}},
                    "names": {}, "concordances": {"wd": "Q90"},
                },
                "geometry": polygon(x=4),
            }
            f_local = {
                "type": "Feature",
                "properties": {
                    "schema_version": 1, "stable_id": "d_local", "source_id": "wof:4",
                    "adm0": {"stable_id": "C_FR", "code_scheme": "iso3166-1", "code": "FR", "name": {"zh": "法国", "en": "France"}},
                    "adm1": None, "adm2": None,
                    "adm3": {"stable_id": "d_local", "code_scheme": "wof", "code": "4", "name": {"zh": "LocalOnly", "en": "LocalOnly", "local": "LocalOnly"}},
                    "names": {"local": "LocalOnly"}, "concordances": {},
                },
                "geometry": polygon(x=6),
            }
            src = root / "in.geojson"
            src.write_text(json.dumps({"type": "FeatureCollection", "features": [f_wof, f_gn, f_wd, f_local]}), encoding="utf-8")
            out = root / "out_packs"
            i18n_builder.build_split_i18n_packs(root, out, input_path=src, config_path=cfg_path, concordances_path=conc_path)
            ja = json.loads((out / "ja.json").read_text(encoding="utf-8"))
            de = json.loads((out / "de.json").read_text(encoding="utf-8"))
            cov = json.loads((out / "coverage_report.json").read_text(encoding="utf-8"))
            self.assertEqual(ja["adm0"]["C_FR"]["adm3"]["d_wof"]["name"], "パリ(WOF)")
            self.assertEqual(ja["adm0"]["C_FR"]["adm3"]["d_gn"]["name"], "パリ")
            self.assertEqual(de["adm0"]["C_FR"]["adm3"]["d_wd"]["name"], "Paris 3 DE")
            self.assertEqual(ja["adm0"]["C_FR"]["adm3"]["d_wd"]["name"], "Paris 3")
            self.assertEqual(ja["adm0"]["C_FR"]["adm3"]["d_local"]["name"], "LocalOnly")
            self.assertNotIn("fallback_langs", ja)
            self.assertEqual(cov["languages"]["ja"]["wof"], 1)
            self.assertEqual(cov["languages"]["ja"]["geonames"], 1)
            self.assertEqual(cov["languages"]["ja"]["english_fallback"], 2)
            self.assertEqual(cov["languages"]["ja"]["local_fallback"], 1)
            self.assertEqual(cov["languages"]["de"]["wikidata"], 1)

    def test_downloader_accepts_space_and_comma_separated_countries(self):
        import subprocess
        for countries_args in (["--countries", "FR", "DE", "JP"], ["--countries", "FR,DE,JP"]):
            proc = subprocess.run(
                [sys.executable, str(ROOT / "etl/downloader.py"), *countries_args, "--dry-run"],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Total Tasks:  3", proc.stdout)

    def test_standalone_custom_overlay_and_minimal_wof_cli_paths(self):
        import subprocess
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            # Path B: standalone custom GeoJSON -> Schema 1 without --wof-source or --policy-mask
            (root / "districts.geojson").write_text(
                json.dumps({
                    "type": "FeatureCollection",
                    "features": [{
                        "type": "Feature",
                        "properties": {"code": "D01", "name": "Central District"},
                        "geometry": polygon(x=10, size=1),
                    }],
                }),
                encoding="utf-8",
            )
            cfg_path = root / "overlay_config.json"
            cfg_path.write_text(
                json.dumps({
                    "custom_overlays": [{
                        "id": "demo_overlay",
                        "enabled": True,
                        "country_code": "SG",
                        "country_name": {"zh": "新加坡", "en": "Singapore"},
                        "code_scheme": "demo",
                        "source_prefix": "demo",
                        "stable_id_prefix": "SG_",
                        "layers": {"district": "districts.geojson"},
                        "fields": {"code": "code", "name": "name", "name_lang": "en"},
                        "hierarchy_strategy": {"type": "spatial_join"},
                    }]
                }),
                encoding="utf-8",
            )
            out_schema1 = root / "schema1.geojson"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "etl/stitcher.py"),
                    "--config",
                    str(cfg_path),
                    "--root",
                    str(root),
                    "--output",
                    str(out_schema1),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            feats = list(geojson_features(out_schema1))
            self.assertEqual(len(feats), 1)
            self.assertEqual(feats[0]["properties"]["stable_id"], "SG_D01")

            # Invalid geometry in custom overlay reports stable_id and disposal advice
            (root / "districts.geojson").write_text(
                json.dumps({
                    "type": "FeatureCollection",
                    "features": [{
                        "type": "Feature",
                        "properties": {"code": "BAD99", "name": "Broken"},
                        "geometry": {"type": "Polygon", "coordinates": [[[0, 0], [1, 1], [0, 1], [1, 0], [0, 0]]]},
                    }],
                }),
                encoding="utf-8",
            )
            bad_proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "etl/stitcher.py"),
                    "--config",
                    str(cfg_path),
                    "--root",
                    str(root),
                    "--output",
                    str(root / "bad_out.geojson"),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertNotEqual(bad_proc.returncode, 0)
            self.assertIn("SG_BAD99", bad_proc.stderr)

            # Path C minimal WOF: mandatory_excluded_countries=[] works without --policy-mask
            db = root / "fr.db"
            with closing(sqlite3.connect(db)) as conn:
                conn.execute("CREATE TABLE geojson(id INTEGER, body TEXT, is_alt INTEGER)")
                conn.executemany(
                    "INSERT INTO geojson VALUES(?,?,0)",
                    [(1, json.dumps(wof_record(77, "region"))), (2, json.dumps(wof_record(101, "county")))],
                )
                conn.commit()
            wof_cfg = root / "wof_only.json"
            wof_cfg.write_text(
                json.dumps({"compliance": {"mandatory_excluded_countries": []}, "custom_overlays": []}),
                encoding="utf-8",
            )
            wof_out = root / "wof_out.geojson"
            wof_proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "etl/stitcher.py"),
                    "--config",
                    str(wof_cfg),
                    "--wof-source",
                    str(db),
                    "--output",
                    str(wof_out),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(wof_proc.returncode, 0, wof_proc.stderr)
            self.assertEqual([f["properties"]["stable_id"] for f in geojson_features(wof_out)], ["wof_101"])

    def test_i18n_script_edge_cases(self):
        import subprocess
        import enrich_concordances
        import prepare_release_languages

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            # 1. enrich_concordances query walks Schema 1 adm0..adm4 packs
            packs_dir = root / "packs"
            packs_dir.mkdir()
            (packs_dir / "en.json").write_text(
                json.dumps({
                    "identity_schema": 1,
                    "lang": "en",
                    "adm0": {
                        "COUNTRY_FR": {
                            "name": "France",
                            "iso": "FR",
                            "adm3": {"sample_district": {"name": "Sample District", "wd": "Q90"}},
                        }
                    },
                }),
                encoding="utf-8",
            )
            names_map, paths_map, ids_map = enrich_concordances._flatten_pack_countries(
                json.loads((packs_dir / "en.json").read_text(encoding="utf-8"))
            )
            self.assertEqual(names_map["sample_district"], "Sample District")
            self.assertEqual(paths_map["sample_district"], "COUNTRY_FR -> sample_district")
            self.assertEqual(ids_map["sample_district"]["wd"], "Q90")

            # 2. run_pipeline rejects unknown stage names
            bad_stage = subprocess.run(
                [sys.executable, str(ROOT / "i18n/run_pipeline.py"), "--db", str(root / "w.db"), "--stages", "build"],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertNotEqual(bad_stage.returncode, 0)
            self.assertIn("Unknown pipeline stage", bad_stage.stderr)

            # 3. prepare_release_languages supports standard WOF SQLite geojson(id, body)
            wof_db = root / "wof_fr.db"
            with closing(sqlite3.connect(wof_db)) as conn:
                conn.execute("CREATE TABLE geojson(id INTEGER, body TEXT, is_alt INTEGER)")
                conn.execute(
                    "INSERT INTO geojson VALUES(?,?,0)",
                    (
                        85633147,
                        json.dumps({
                            "type": "Feature",
                            "properties": {
                                "wof:id": 85633147,
                                "wof:placetype": "country",
                                "iso:country": "FR",
                                "wof:name": "France",
                                "name:deu_x_preferred": ["Frankreich"],
                                "wof:concordances": {"wd:id": "Q142"},
                            },
                            "geometry": polygon(),
                        }),
                    ),
                )
                conn.commit()
            rel_out = root / "release_i18n"
            prepare_release_languages.prepare(ROOT / "data/sample/sample.geojson", wof_db, rel_out)
            de_pack = json.loads((rel_out / "de.json").read_text(encoding="utf-8"))
            self.assertEqual(de_pack["adm0"]["COUNTRY_FR"]["name"], "Frankreich")

    def test_custom_adm4_import_and_disputed_border_clipping(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            # 1. Partial ADM4 overlay (Nanshan 440305 split into 2 subdistricts; Futian 440304 kept at ADM3)
            (root / "provinces.geojson").write_text(
                json.dumps({
                    "type": "FeatureCollection",
                    "features": [{"type": "Feature", "properties": {"gb": "440000", "name": "广东省"}, "geometry": polygon(0, 10)}],
                }),
                encoding="utf-8",
            )
            (root / "cities.geojson").write_text(
                json.dumps({
                    "type": "FeatureCollection",
                    "features": [{"type": "Feature", "properties": {"gb": "440300", "name": "深圳市"}, "geometry": polygon(0, 5)}],
                }),
                encoding="utf-8",
            )
            (root / "districts.geojson").write_text(
                json.dumps({
                    "type": "FeatureCollection",
                    "features": [
                        {"type": "Feature", "properties": {"gb": "440305", "name": "南山区"}, "geometry": polygon(0, 2)},
                        {"type": "Feature", "properties": {"gb": "440304", "name": "福田区"}, "geometry": polygon(2, 2)},
                    ],
                }),
                encoding="utf-8",
            )
            (root / "townships.geojson").write_text(
                json.dumps({
                    "type": "FeatureCollection",
                    "features": [
                        {"type": "Feature", "properties": {"gb": "440305007000", "name": "粤海街道"}, "geometry": polygon(0, 1)},
                        {"type": "Feature", "properties": {"gb": "440305001", "name": "南头街道"}, "geometry": polygon(1, 1)},
                    ],
                }),
                encoding="utf-8",
            )
            cfg = {
                "custom_overlays": [{
                    "id": "cn_adm4_demo",
                    "country_code": "CN",
                    "country_name": {"zh": "中国", "en": "China"},
                    "code_scheme": "gb2260",
                    "source_prefix": "custom",
                    "stable_id_prefix": "CN_",
                    "adapter": "china_gb2260",
                    "layers": {
                        "province": "provinces.geojson",
                        "city": "cities.geojson",
                        "district": "districts.geojson",
                        "township": "townships.geojson",
                    },
                    "fields": {"code": "gb", "name": "name", "name_lang": "zh"},
                    "hierarchy_strategy": {"type": "code_prefix"},
                }]
            }
            feats = stitcher.load_custom_overlays(root, cfg)
            by_id = {f["properties"]["stable_id"]: f["properties"] for f in feats}
            # Nanshan parent polygon is suppressed (covered by its 2 ADM4 subdistricts); Futian ADM3 remains
            self.assertEqual(set(by_id), {"CN_440304", "CN_440305007", "CN_440305001"})
            self.assertIsNone(by_id["CN_440304"]["adm4"])
            self.assertEqual(by_id["CN_440305007"]["adm3"]["code"], "440305")
            self.assertEqual(by_id["CN_440305007"]["adm4"]["code"], "440305007")
            self.assertEqual(by_id["CN_440305007"]["adm4"]["code_scheme"], "gb10114")

            # 2. Disputed border clipping & sliver filtering (--clip-policy-overlap + --min-clipped-ratio)
            mask = stitcher.shape(polygon(x=0, size=10))
            completely_inside = {
                "type": "Feature",
                "properties": {"stable_id": "wof_inside"},
                "geometry": polygon(x=1, size=2),
            }
            tiny_sliver = {
                "type": "Feature",
                "properties": {"stable_id": "wof_sliver"},
                "geometry": {"type": "Polygon", "coordinates": [[[8.02, 0], [10.02, 0], [10.02, 1], [8.02, 1], [8.02, 0]]]},
            }  # 99% inside mask, 1% (0.02 / 2.0) outside
            straddling_neighbor = {
                "type": "Feature",
                "properties": {"stable_id": "wof_neighbor"},
                "geometry": {"type": "Polygon", "coordinates": [[[8, 0], [12, 0], [12, 1], [8, 1], [8, 0]]]},
            }  # 50% outside mask (x in 10..12)

            kept_default = list(
                stitcher.exclude_policy_overlaps([completely_inside, tiny_sliver, straddling_neighbor], mask, clip=True)
            )
            self.assertEqual([r["properties"]["stable_id"] for r in kept_default], ["wof_sliver", "wof_neighbor"])

            kept_filtered = list(
                stitcher.exclude_policy_overlaps(
                    [completely_inside, tiny_sliver, straddling_neighbor],
                    mask,
                    clip=True,
                    min_clipped_ratio=0.05,
                )
            )
            self.assertEqual([r["properties"]["stable_id"] for r in kept_filtered], ["wof_neighbor"])
            self.assertAlmostEqual(stitcher.shape(kept_filtered[0]["geometry"]).bounds[0], 10.0)

            # 3. Sub-polygon crumb pruning preserves untouched small islands while dropping cut crumbs
            straddling_with_crumb_and_island = {
                "type": "Feature",
                "properties": {"stable_id": "wof_complex"},
                "geometry": {
                    "type": "MultiPolygon",
                    "coordinates": [
                        # Main body straddling mask right edge (x=8..12, y=0..1) PLUS narrow neck poking 0.001 above mask top (y=10..10.001)
                        [[[8, 0], [12, 0], [12, 1], [9.01, 1], [9.01, 10.001], [9.0, 10.001], [9.0, 1], [8, 1], [8, 0]]],
                        # Genuine tiny offshore island far outside mask (x=20..20.002, y=0..0.002, area=4e-6)
                        [[[20.0, 0.0], [20.002, 0.0], [20.002, 0.002], [20.0, 0.002], [20.0, 0.0]]],
                    ],
                },
            }
            cleaned = list(
                stitcher.exclude_policy_overlaps(
                    [straddling_with_crumb_and_island],
                    mask,
                    clip=True,
                    min_clipped_ratio=0.05,
                    min_sliver_area=1e-4,
                )
            )
            self.assertEqual(len(cleaned), 1)
            cleaned_geom = stitcher.shape(cleaned[0]["geometry"])
            # Must keep exactly 2 parts: the main right-side body (x=10..12) AND the untouched tiny offshore island (x=20..20.002),
            # while dropping the severed border crumb at x=5..5.01, y=10..10.001!
            self.assertEqual(cleaned_geom.geom_type, "MultiPolygon")
            self.assertEqual(len(cleaned_geom.geoms), 2)
            xs = sorted(round(p.bounds[0], 2) for p in cleaned_geom.geoms)
            self.assertEqual(xs, [10.0, 20.0])

            # 4. build_auto_policy_mask unions enabled custom_overlays automatically
            auto_mask = stitcher.build_auto_policy_mask(root, cfg)
            self.assertAlmostEqual(auto_mask.area, 100.0)

    def test_partial_tianditu_layer_combinations_degrade_gracefully(self):
        import subprocess
        suffix = ".exe" if sys.platform == "win32" else ""
        builder = ROOT / "target/debug" / ("terrabound-FGBbuilder" + suffix)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            # Omit "adapter" explicitly to verify auto-resolution via country_code="CN" -> ChinaGb2260Adapter
            full_cfg_template = {
                "custom_overlays": [{
                    "id": "china_tianditu",
                    "enabled": True,
                    "country_code": "CN",
                    "country_name": {"zh": "中国", "en": "China"},
                    "code_scheme": "gb2260",
                    "source_prefix": "tianditu",
                    "stable_id_prefix": "CN_",
                    "layers": {
                        "province": "中国_省.geojson",
                        "city": "中国_市.geojson",
                        "district": "中国_县.geojson",
                    },
                    "fields": {"code": "gb", "name": "name", "name_lang": "zh"},
                    "hierarchy_strategy": {"type": "code_prefix"},
                }]
            }

            # Case A: ONLY 中国_县.geojson downloaded — default blocks with prompt & impact; allow_partial=True proceeds!
            (root / "中国_县.geojson").write_text(
                json.dumps({
                    "type": "FeatureCollection",
                    "features": [
                        {"type": "Feature", "properties": {"gb": "156420704", "name": "鄂城区"}, "geometry": polygon(0, 1)},
                        {"type": "Feature", "properties": {"gb": "156110108", "name": "海淀区"}, "geometry": polygon(2, 1)},
                    ],
                }),
                encoding="utf-8",
            )
            with self.assertRaises(FileNotFoundError) as ctx:
                stitcher.load_custom_overlays(root, full_cfg_template)
            err_msg = str(ctx.exception)
            self.assertIn("--allow-partial-layers", err_msg)
            self.assertIn("Impact if forced", err_msg)

            feats_county_only = stitcher.load_custom_overlays(root, full_cfg_template, allow_partial=True)
            by_sid = {f["properties"]["stable_id"]: f["properties"] for f in feats_county_only}
            self.assertEqual(set(by_sid), {"CN_420704", "CN_110108"})
            self.assertEqual(by_sid["CN_420704"]["adm1"]["name"]["zh"], "湖北省")
            self.assertEqual(by_sid["CN_420704"]["adm1"]["name"]["en"], "Hubei Province")
            self.assertIsNone(by_sid["CN_420704"]["adm2"])
            self.assertEqual(stitcher.build_auto_policy_mask(root, full_cfg_template, allow_partial=True).area, 2.0)

            # Case B: ONLY 中国_市.geojson downloaded (municipality 156110000 + prefecture 156440300)
            (root / "中国_县.geojson").unlink()
            (root / "中国_市.geojson").write_text(
                json.dumps({
                    "type": "FeatureCollection",
                    "features": [
                        {"type": "Feature", "properties": {"gb": "156110000", "name": "北京市"}, "geometry": polygon(0, 2)},
                        {"type": "Feature", "properties": {"gb": "156440300", "name": "深圳市"}, "geometry": polygon(3, 2)},
                    ],
                }),
                encoding="utf-8",
            )
            feats_city_only = stitcher.load_custom_overlays(root, full_cfg_template, allow_partial=True)
            by_city = {f["properties"]["stable_id"]: f["properties"] for f in feats_city_only}
            self.assertEqual(set(by_city), {"CN_110000", "CN_440300"})
            self.assertIsNone(by_city["CN_110000"]["adm2"])
            self.assertEqual(by_city["CN_440300"]["adm1"]["name"]["zh"], "广东省")
            self.assertEqual(by_city["CN_440300"]["adm2"]["name"]["zh"], "深圳市")
            if builder.is_file():
                city_geojson = root / "city_out.geojson"
                stitcher.write_stitched(city_geojson, feats_city_only)
                subprocess.run([str(builder), "--input", str(city_geojson), "--output", str(root / "city.fgb")], check=True)

            # Case C: ONLY 中国_省.geojson downloaded
            (root / "中国_市.geojson").unlink()
            (root / "中国_省.geojson").write_text(
                json.dumps({
                    "type": "FeatureCollection",
                    "features": [
                        {"type": "Feature", "properties": {"gb": "156410000", "name": "河南省"}, "geometry": polygon(0, 3)},
                    ],
                }),
                encoding="utf-8",
            )
            feats_prov_only = stitcher.load_custom_overlays(root, full_cfg_template, allow_partial=True)
            self.assertEqual(len(feats_prov_only), 1)
            self.assertEqual(feats_prov_only[0]["properties"]["stable_id"], "CN_410000")
            self.assertIsNone(feats_prov_only[0]["properties"]["adm2"])
            self.assertIsNone(feats_prov_only[0]["properties"]["adm3"])

            # Case D: Non-China countries (JP inline parent recovery + FR WOF spatial ADM1 recovery when province layer missing!)
            (root / "jp_districts.geojson").write_text(
                json.dumps({
                    "type": "FeatureCollection",
                    "features": [{
                        "type": "Feature",
                        "properties": {"code": "13113", "name": "渋谷区", "pref_code": "13", "pref_name": "東京都"},
                        "geometry": polygon(139, 1),
                    }],
                }),
                encoding="utf-8",
            )
            jp_cfg = {
                "custom_overlays": [{
                    "id": "jp_mlit_partial",
                    "country_code": "JP",
                    "country_name": {"zh": "日本", "en": "Japan"},
                    "layers": {"province": "jp_missing_prefs.geojson", "district": "jp_districts.geojson"},
                    "fields": {
                        "code": "code",
                        "name": "name",
                        "province_code": "pref_code",
                        "province_name": "pref_name",
                        "name_lang": "local",
                    },
                    "hierarchy_strategy": {"type": "parent_field"},
                }]
            }
            with self.assertRaises(FileNotFoundError) as jp_err:
                stitcher.load_custom_overlays(root, jp_cfg)
            self.assertIn("--allow-partial-layers", str(jp_err.exception))
            jp_feats = stitcher.load_custom_overlays(root, jp_cfg, allow_partial=True)
            self.assertEqual(jp_feats[0]["properties"]["adm1"]["code"], "13")
            self.assertEqual(jp_feats[0]["properties"]["adm1"]["name"]["local"], "東京都")

            # FR district-only with WOF spatial ADM1 recovery
            (root / "fr_districts.geojson").write_text(
                json.dumps({
                    "type": "FeatureCollection",
                    "features": [{
                        "type": "Feature",
                        "properties": {"code": "75", "name": "Paris"},
                        "geometry": polygon(2, 1),
                    }],
                }),
                encoding="utf-8",
            )
            fr_enrichment = stitcher.WofEnrichmentIndex()
            fr_enrichment.add_wof_record({
                "type": "Feature",
                "properties": {
                    "wof:id": 85683497,
                    "wof:placetype": "region",
                    "iso:country": "FR",
                    "wof:name": "Île-de-France",
                    "name:eng_x_preferred": ["Ile-de-France"],
                    "name:zho_cn_x_preferred": ["法兰西岛"],
                },
                "geometry": polygon(0, 5),
            })
            fr_cfg = {
                "custom_overlays": [{
                    "id": "fr_partial",
                    "country_code": "FR",
                    "country_name": {"zh": "法国", "en": "France"},
                    "layers": {"province": "fr_missing_regions.geojson", "district": "fr_districts.geojson"},
                    "fields": {"code": "code", "name": "name", "name_lang": "en"},
                    "hierarchy_strategy": {"type": "spatial_join"},
                }]
            }
            fr_feats = stitcher.load_custom_overlays(root, fr_cfg, enrichment=fr_enrichment, allow_partial=True)
            self.assertEqual(fr_feats[0]["properties"]["adm1"]["stable_id"], "wof_85683497")
            self.assertEqual(fr_feats[0]["properties"]["adm1"]["name"]["zh"], "法兰西岛")

    def test_wikipedia_pagination_schema1_pip_and_backfill(self):
        from i18n import fetch_wikipedia_places

        pages_seq = [
            {
                "continue": {"cocontinue": "7436945|coord", "llcontinue": "7436945|zh", "continue": "||"},
                "query": {
                    "pages": {
                        "7436945": {
                            "pageid": 7436945,
                            "title": "Cërrik",
                            "pageprops": {"wikibase_item": "Q18730"},
                            "langlinks": [{"lang": "de", "*": "Cërrik"}, {"lang": "fr", "*": "Cërrik"}],
                            "revisions": [{"slots": {"main": {"*": "{{Infobox settlement\n| postal_code = 3007\n}}"}}}],
                        }
                    }
                },
            },
            {
                "query": {
                    "pages": {
                        "7436945": {
                            "pageid": 7436945,
                            "title": "Cërrik",
                            "coordinates": [{"lat": 41.0267, "lon": 19.9894}],
                            "langlinks": [{"lang": "zh", "*": "策里克"}],
                        }
                    }
                },
            },
        ]
        with patch.object(fetch_wikipedia_places, "_wiki_get", side_effect=pages_seq):
            batch = fetch_wikipedia_places.fetch_page_batch(["Cërrik"])
        self.assertIn("Cërrik", batch)
        self.assertEqual(batch["Cërrik"]["lat"], 41.0267)
        self.assertEqual(batch["Cërrik"]["lon"], 19.9894)
        self.assertEqual(batch["Cërrik"]["postal_code"], "3007")
        self.assertEqual(batch["Cërrik"]["langlinks"]["zh"], "策里克")

        with tempfile.TemporaryDirectory() as tmp:
            gj_path = Path(tmp) / "al_schema1.geojson"
            gj_path.write_text(
                json.dumps({
                    "type": "FeatureCollection",
                    "features": [{
                        "type": "Feature",
                        "properties": {
                            "adm0": {"stable_id": "COUNTRY_AL", "code": "AL", "name": {"zh": "阿尔巴尼亚", "en": "Albania", "local": "Shqipëri"}},
                            "adm1": {"stable_id": "wof_85667815", "code": "AL-03", "name": {"zh": "爱尔巴桑州", "en": "Elbasan", "local": "Elbasan"}},
                            "adm3": {"stable_id": "wof_1108720849", "code": "wof_1108720849", "name": {"zh": "", "en": "Cërrik", "local": "Cërrik"}},
                        },
                        "geometry": {
                            "type": "Polygon",
                            "coordinates": [[[19.9, 40.95], [20.1, 40.95], [20.1, 41.1], [19.9, 41.1], [19.9, 40.95]]],
                        },
                    }],
                }),
                encoding="utf-8",
            )
            tree, geoms, meta = fetch_wikipedia_places.build_spatial_index(gj_path)
            self.assertIsNotNone(tree)
            self.assertEqual(len(geoms), 1)
            self.assertEqual(meta[0], ("wof_1108720849", "AL", "adm3", "Cërrik"))

        cache = {
            "Cërrik": {
                "page_id": 7436945,
                "en_title": "Cërrik",
                "wd_qid": "Q18730",
                "lat": None,
                "lon": None,
                "country_code_hint": "AL",
                "langlinks": {"fr": "Cërrik"},
            }
        }
        c_filled, l_filled = fetch_wikipedia_places.backfill_cache_from_wikidata(
            cache,
            country_filter={"AL"},
            workers=1,
            batch_fn=lambda qids: {
                "Q18730": {"lat": 41.0267, "lon": 19.9894, "langlinks": {"zh": "策里克"}}
            },
        )
        self.assertEqual(c_filled, 1)
        self.assertEqual(l_filled, 1)
        self.assertEqual(cache["Cërrik"]["langlinks"]["zh"], "策里克")

    def test_eponymous_seat_inheritance_and_foreign_admin_prefix_protection(self):
        from i18n import db_manager, fetch_concordance_i18n, transliterator

        concordances_db = {
            "Q13037405": {
                "_sitelinks_checked": True,
                "_claims": {"seat_qids": ["Q816187"], "en_raw": "Belsh Municipality"},
                "en": {"value": "Belsh Municipality", "source": "wikidata"},
            },
            "Q222": {
                "_sitelinks_checked": True,
                "_claims": {"seat_qids": ["Q19689"], "en_raw": "Albania"},
                "en": {"value": "Albania", "source": "wikidata"},
            },
        }
        languages = [{"code": "en"}, {"code": "zh"}]

        def fake_fetch(qids, _langs):
            out = {}
            if "Q816187" in qids:
                out["Q816187"] = {
                    "_sitelinks_checked": True,
                    "_claims": {"en_raw": "Belsh"},
                    "en": {"value": "Belsh", "source": "wikidata"},
                    "zh": {"value": "贝尔什", "source": "wikidata"},
                }
            if "Q19689" in qids:
                out["Q19689"] = {
                    "_sitelinks_checked": True,
                    "_claims": {"en_raw": "Tirana"},
                    "en": {"value": "Tirana", "source": "wikidata"},
                    "zh": {"value": "地拉那", "source": "wikidata"},
                }
            return out

        inherited = fetch_concordance_i18n.inherit_eponymous_seat_translations(
            concordances_db,
            ["Q13037405", "Q222"],
            languages,
            qid_fallback_names={"Q13037405": ["Belsh"]},
            fetch_fn=fake_fetch,
            max_workers=1,
        )
        self.assertEqual(inherited, 1)
        self.assertEqual(concordances_db["Q13037405"]["zh"]["value"], "贝尔什")
        self.assertNotIn("zh", concordances_db["Q222"])

        # Foreign admin prefixes must be stripped before phonetic transliteration
        self.assertEqual(transliterator.split_en_stem_and_suffix("Njësia administrative Cërrik"), ("Cërrik", None))
        self.assertEqual(transliterator.split_en_stem_and_suffix("Bashkia Belsh"), ("Belsh", "municipality"))
        self.assertEqual(transliterator.split_en_stem_and_suffix("Komuna e Klosit"), ("Klosit", "town"))
        self.assertEqual(transliterator.split_en_stem_and_suffix("Municipio de Caranavi"), ("Caranavi", "municipality"))
        self.assertEqual(transliterator.split_en_stem_and_suffix("Kota Cirebon"), ("Cirebon", "city"))

        # DB resolution must keep clean WOF `en_default` instead of foreign-prefixed Wikidata `en`
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "i18n.db"
            cfg_path = ROOT / "i18n" / "config.json"
            conn = db_manager.open_db(db_path)
            try:
                cfg, lang_rules = db_manager.sync_config_to_db(conn, cfg_path)
                now = db_manager.utc_now()
                conn.execute(
                    "INSERT INTO entities(stable_id, level, country_code, parent_id, en_default, local_default, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("wof_1108720849", "adm3", "AL", None, "Cërrik", "Cërrik", now),
                )
                db_manager.upsert_translation(conn, "wof_1108720849", "en", "wof", "Cërrik", lang_rules, now)
                db_manager.upsert_translation(conn, "wof_1108720849", "en", "wikidata", "Njësia administrative Cërrik", lang_rules, now)
                db_manager.upsert_translation(conn, "wof_1108720849", "zh", "wikipedia", "策里克", lang_rules, now)
                conn.commit()
                db_manager.resolve_all(conn)
                en_val = conn.execute(
                    "SELECT final_name FROM resolved_names WHERE stable_id = 'wof_1108720849' AND lang_code = 'en'"
                ).fetchone()[0]
                zh_val = conn.execute(
                    "SELECT final_name FROM resolved_names WHERE stable_id = 'wof_1108720849' AND lang_code = 'zh'"
                ).fetchone()[0]
                self.assertEqual(en_val, "Cërrik")
                self.assertEqual(zh_val, "策里克")
            finally:
                conn.close()

    def test_sanitizer_cn_overlay_protection_and_numbered_divisions(self):
        from i18n import db_manager, transliterator

        # OpenCC Simplified normalization protects Mainland `乾安`/`乾县` while converting Traditional leaks
        self.assertEqual(transliterator.normalize_zh_simplified("乾安县"), "乾安县")
        self.assertEqual(transliterator.normalize_zh_simplified("乾县"), "乾县")
        self.assertEqual(transliterator.normalize_zh_simplified("瑪雅貝克省"), "玛雅贝克省")
        self.assertEqual(transliterator.normalize_zhhk_traditional("卡塔马卡省"), "卡塔馬卡省")

        # Sanitizer strips disambiguators, underscores, unbalanced parens, and rejects meta/river/Wayback noise
        self.assertIsNone(db_manager.sanitize_translation_value("list of districts and counties of Incheon", "en", "wikidata"))
        self.assertIsNone(db_manager.sanitize_translation_value("Template:Nereids", "en", "wikidata"))
        self.assertIsNone(db_manager.sanitize_translation_value("4115 （页面存档备份，存于互联网档案馆", "zh", "web_evidence"))
        self.assertIsNone(db_manager.sanitize_translation_value("0.677 (中等", "zh", "web_evidence"))
        self.assertIsNone(db_manager.sanitize_translation_value("圣索沃尔 (消歧义)", "zh", "wikidata"))
        self.assertIsNone(db_manager.sanitize_translation_value("キ江 (河川)", "ja", "wikidata"))
        self.assertEqual(db_manager.sanitize_translation_value("مقاطعة_بهارك_(بدخشان)", "ar", "wikidata"), "مقاطعة بهارك")
        self.assertEqual(db_manager.sanitize_translation_value("金斯县（国王县", "zh", "web_evidence"), "金斯县")
        self.assertEqual(db_manager.sanitize_translation_value("奥利文萨 (巴西)", "zh", "wikidata"), "奥利文萨")
        self.assertEqual(db_manager.sanitize_translation_value("刚果（金）", "zh", "cldr"), "刚果（金）")
        self.assertEqual(db_manager.sanitize_translation_value("I.D. No. 9 (Banff)", "en", "wof"), "I.D. No. 9 (Banff)")
        self.assertEqual(db_manager.sanitize_translation_value("Barahona, Dominican Republic", "en", "wikipedia"), "Barahona")

        # Numbered divisions & expanded English/German administrative prefixes
        self.assertEqual(transliterator.transliterate_entity("Division No. 11", None, "zh")[0], "第11分区")
        self.assertEqual(transliterator.transliterate_entity("Division No. 11", None, "zh-hk")[0], "第11分區")
        self.assertTrue(transliterator.transliterate_entity("Municipal District of Willow Creek No. 26", None, "zh")[0].endswith("市政区第26号"))
        self.assertEqual(transliterator.split_en_stem_and_suffix("District Council of Cleve"), ("Cleve", "district"))
        self.assertEqual(transliterator.split_en_stem_and_suffix("Kreisfreie Stadt Passau"), ("Passau", "city"))
        self.assertIsNone(db_manager.sanitize_translation_value("鄂城区", "en", "wof"))
        self.assertEqual(transliterator.zh_to_target("永川区", "en"), ("Yongchuan District", "zh_pinyin_to_en_v1"))

        # Authoritative CN custom overlay (`tianditu:...` & parent `code_scheme='gb2260'`) keeps official Chinese names & purges false-positive gn/wd
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "cn.db"
            conn = db_manager.open_db(db_path)
            try:
                _, lang_rules = db_manager.sync_config_to_db(conn, ROOT / "i18n" / "config.json")
                now = db_manager.utc_now()
                conn.execute(
                    "INSERT INTO entities(stable_id, level, country_code, parent_id, source_id, code_scheme, en_default, local_default, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    ("CN_510100", "adm2", "CN", None, None, "gb2260", "Chengdu", "成都市", now),
                )
                conn.execute(
                    "INSERT INTO entities(stable_id, level, country_code, parent_id, source_id, code_scheme, en_default, local_default, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    ("CN_230102", "adm3", "CN", None, "tianditu:230102", "gb2260", "Daoli District", "道里区", now),
                )
                db_manager.upsert_translation(conn, "CN_510100", "zh", "wof", "成都市", lang_rules, now)
                db_manager.upsert_translation(conn, "CN_510100", "zh", "wikidata", "武安镇", lang_rules, now)
                db_manager.upsert_identifier(conn, "CN_230102", "gn", "999999", "geonames_enrichment")
                db_manager.upsert_translation(conn, "CN_230102", "zh", "wof", "道里区", lang_rules, now)
                db_manager.upsert_translation(conn, "CN_230102", "en", "wof", "Daoli District", lang_rules, now)
                db_manager.upsert_translation(conn, "CN_230102", "zh", "geonames", "阜阳市", lang_rules, now)
                db_manager.upsert_translation(conn, "CN_230102", "en", "geonames", "Fuyang", lang_rules, now)
                conn.commit()
                db_manager.sanitize_existing_db(conn, lang_rules)
                db_manager.resolve_all(conn)
                cd_zh = conn.execute("SELECT final_name FROM resolved_names WHERE stable_id='CN_510100' AND lang_code='zh'").fetchone()[0]
                zh_v = conn.execute("SELECT final_name FROM resolved_names WHERE stable_id='CN_230102' AND lang_code='zh'").fetchone()[0]
                en_v = conn.execute("SELECT final_name FROM resolved_names WHERE stable_id='CN_230102' AND lang_code='en'").fetchone()[0]
                gn_left = conn.execute("SELECT COUNT(*) FROM entity_identifiers WHERE stable_id='CN_230102' AND id_type='gn'").fetchone()[0]
                self.assertEqual(cd_zh, "成都市")
                self.assertEqual(zh_v, "道里区")
                self.assertEqual(en_v, "Daoli District")
                self.assertEqual(gn_left, 0)
            finally:
                conn.close()



class Response:
    def __init__(self,status=200,headers=None,data=b""):
        self.status_code=status
        self.headers=headers or {}
        self.data=data
    def __enter__(self): return self
    def __exit__(self,*args): pass
    def raise_for_status(self):
        if self.status_code>=400:
            raise downloader.requests.HTTPError(str(self.status_code))
    def iter_content(self,chunk_size):
        for start in range(0,len(self.data),chunk_size):
            yield self.data[start:start+chunk_size]


class DownloadTests(unittest.TestCase):
    data=b"abcdefgh"*(256*1024)
    def download(self,mode,root,expected=None):
        count=[]
        def get(url,headers,**kwargs):
            count.append(headers)
            requested=headers.get("Range")
            if requested and mode!="ignore":
                start,end=map(int,requested.removeprefix("bytes=").split("-"))
                content_range=f"bytes {start}-{end}/{len(self.data)}"
                data=self.data[start:end+1]
                if mode=="416": return Response(416)
                if mode=="wrong": content_range=f"bytes 0-1/{len(self.data)}"
                if mode=="short": data=data[:-1]
                return Response(206,{"Content-Range":content_range,"ETag":'"version-1"'},data)
            return Response(200,{"Content-Length":str(len(self.data))},self.data)
        with patch.object(downloader.requests,"head",return_value=Response(200,{"Content-Length":str(len(self.data)),"Accept-Ranges":"bytes","ETag":'"version-1"'})),patch.object(downloader.requests,"get",side_effect=get):
            result=downloader.download_parallel("https://example.invalid/file",str(root/"data.bin"),num_workers=2,chunk_size_mb=1,expected_sha256=expected)
        return result,count

    def test_200_is_a_full_restart_not_an_extra_chunk(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            result,requests=self.download("ignore",root)
            self.assertTrue(result)
            self.assertEqual((root/"data.bin").read_bytes(),self.data)
            self.assertTrue(any("Range" not in headers for headers in requests))

    def test_wrong_short_206_416_and_digest_never_replace_good_file(self):
        for mode,digest in [("wrong",None),("short",None),("416",None),("valid","0"*64)]:
            with self.subTest(mode=mode),tempfile.TemporaryDirectory() as temporary:
                root=Path(temporary)
                (root/"data.bin").write_bytes(b"old good package")
                self.assertFalse(self.download(mode,root,digest)[0])
                self.assertEqual((root/"data.bin").read_bytes(),b"old good package")

    def test_corrupt_completed_blocks_are_retried(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            (root/"data.bin.tmp").write_bytes(b"\0"*len(self.data))
            identity={"url":"https://example.invalid/file","size":len(self.data),"chunk_size":1024*1024,
                "version":{"If-Match":'"version-1"'},"expected_sha256":None}
            (root/"data.bin.chunks.json").write_text(json.dumps({"identity":identity,"completed":{
                "0":hashlib.sha256(self.data[:1024*1024]).hexdigest(),"-1":"bad","999":"bad"}}),encoding="utf-8")
            result,requests=self.download("valid",root)
            self.assertTrue(result)
            self.assertEqual(len(requests),2)
            self.assertEqual((root/"data.bin").read_bytes(),self.data)

    def test_truncated_resume_is_recreated_and_extraction_is_atomic(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            (root/"data.bin.tmp").write_bytes(b"truncated")
            (root/"data.bin.chunks.json").write_text("{}")
            self.assertTrue(self.download("valid",root)[0])
            compressed=root/"bad.bz2"
            compressed.write_bytes(b"invalid bz2")
            destination=root/"source.db"
            destination.write_bytes(b"old database")
            self.assertIsNone(downloader.extract_bz2(str(compressed),str(destination),force=True))
            self.assertEqual(destination.read_bytes(),b"old database")


class SourceSwitchAndPermissiveBackfillTests(unittest.TestCase):
    def test_etl_permissive_license_gate_geoboundaries_and_osm_switch(self):
        import backfill_boundaries as bf

        # 1. Strict permissive license gate accepts CC BY 4.0 / CC0 / Public Domain / Etalab and rejects ODbL / CC BY-SA / GADM / NC
        self.assertTrue(bf.is_permissive_gb_license("Creative Commons Attribution 4.0 International (CC BY 4.0)"))
        self.assertTrue(bf.is_permissive_gb_license("CC0 1.0 Universal"))
        self.assertTrue(bf.is_permissive_gb_license("Public Domain"))
        self.assertTrue(bf.is_permissive_gb_license("Etalab Open Licence 2.0"))
        self.assertFalse(bf.is_permissive_gb_license("Open Database License (ODbL 1.0)"))
        self.assertFalse(bf.is_permissive_gb_license("Creative Commons Attribution-ShareAlike 4.0 (CC BY-SA 4.0)"))
        self.assertFalse(bf.is_permissive_gb_license("CC BY-NC 4.0"))
        self.assertFalse(bf.is_permissive_gb_license("GADM Academic / Non-Commercial"))
        self.assertFalse(bf.is_permissive_gb_license(""))

        # 2. Antimeridian polygon sanitization splits across +-180 cleanly and passes check_geometry
        anti_poly = {
            "type": "Polygon",
            "coordinates": [[[179.8, 7.0], [-179.8, 7.0], [-179.8, 7.4], [179.8, 7.4], [179.8, 7.0]]],
        }
        cleaned_anti = bf.sanitize_and_validate_polygon(anti_poly)
        self.assertIsNotNone(cleaned_anti)
        stitcher.check_geometry(cleaned_anti)

        # 3. Gap extraction + geoBoundaries license-gated backfill (MW CC BY 4.0 accepted; NC ODbL rejected) + local permissive dir
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wof_db = root / "gaps_src.db"
            with closing(sqlite3.connect(wof_db)) as conn:
                conn.execute("CREATE TABLE geojson(id INTEGER, body TEXT, is_alt INTEGER)")
                conn.executemany(
                    "INSERT INTO geojson VALUES(?,?,0)",
                    [
                        (
                            9001,
                            json.dumps({
                                "type": "Feature",
                                "properties": {
                                    "wof:id": 9001,
                                    "wof:placetype": "county",
                                    "iso:country": "MW",
                                    "wof:name": "Lilongwe",
                                    "wof:concordances": {"wd:id": "Q1050"},
                                    "geom:longitude": 33.78,
                                    "geom:latitude": -13.98,
                                },
                                "geometry": {"type": "Point", "coordinates": [33.78, -13.98]},
                            }),
                        ),
                        (
                            9002,
                            json.dumps({
                                "type": "Feature",
                                "properties": {
                                    "wof:id": 9002,
                                    "wof:placetype": "county",
                                    "iso:country": "NC",
                                    "wof:name": "Noumea",
                                    "geom:longitude": 166.45,
                                    "geom:latitude": -22.27,
                                },
                                "geometry": {"type": "Point", "coordinates": [166.45, -22.27]},
                            }),
                        ),
                    ],
                )
                conn.commit()

            gaps = bf.extract_wof_gaps(wof_db)
            self.assertEqual(len(gaps["point_records"]), 2)

            class FakeResp:
                def __init__(self, status_code, payload):
                    self.status_code = status_code
                    self._payload = payload

                def json(self):
                    return self._payload

            class FakeSession:
                def get(self, url, **_kwargs):
                    if "/MWI/ADM3/" in url:
                        return FakeResp(200, {
                            "boundaryID": "MWI-ADM3-1",
                            "boundaryLicense": "Creative Commons Attribution 4.0 International (CC BY 4.0)",
                            "gjDownloadURL": "https://fake.local/mwi_adm3.geojson",
                        })
                    if url == "https://fake.local/mwi_adm3.geojson":
                        return FakeResp(200, {
                            "type": "FeatureCollection",
                            "features": [{
                                "type": "Feature",
                                "properties": {"shapeName": "Lilongwe District", "shapeISO": "MW-LI"},
                                "geometry": {
                                    "type": "Polygon",
                                    "coordinates": [[[33.5, -14.2], [34.1, -14.2], [34.1, -13.7], [33.5, -13.7], [33.5, -14.2]]],
                                },
                            }],
                        })
                    if "/NCL/" in url:
                        return FakeResp(200, {
                            "boundaryID": "NCL-ADM3-ODBL",
                            "boundaryLicense": "Open Database License (ODbL 1.0)",
                            "gjDownloadURL": "https://fake.local/ncl_odbl.geojson",
                        })
                    return FakeResp(404, {})

            by_wof_id = {}
            gb_stats = bf.backfill_from_geoboundaries(gaps["point_records"], by_wof_id, session=FakeSession())
            self.assertEqual(gb_stats["matched"], 1)
            self.assertGreaterEqual(gb_stats["skipped_license"], 1)
            self.assertIn("9001", by_wof_id)
            self.assertNotIn("9002", by_wof_id)
            self.assertTrue(by_wof_id["9001"]["source"].startswith("geoboundaries:"))

            # Recover NC via local permissive IGN Etalab GeoJSON directory
            local_dir = root / "local_ign"
            local_dir.mkdir()
            (local_dir / "NC_adm3.geojson").write_text(
                json.dumps({
                    "type": "FeatureCollection",
                    "features": [{
                        "type": "Feature",
                        "properties": {"NOM": "Noumea"},
                        "geometry": {
                            "type": "Polygon",
                            "coordinates": [[[166.3, -22.4], [166.6, -22.4], [166.6, -22.1], [166.3, -22.1], [166.3, -22.4]]],
                        },
                    }],
                }),
                encoding="utf-8",
            )
            local_hits = bf.backfill_from_local_dir(local_dir, gaps["point_records"], by_wof_id)
            self.assertEqual(local_hits, 1)
            self.assertIn("9002", by_wof_id)

            # 4. stitcher.filter_supplemental_boundaries honors allow_osm switch without losing permissive records
            mixed_supp = {
                "by_wof_id": {
                    "9001": by_wof_id["9001"],
                    "9999": {"wof_id": 9999, "source": "osm:relation/123", "license": "ODbL-1.0", "geometry": polygon()},
                },
                "by_country": {
                    "XK": {"iso_country": "XK", "source": "natural_earth_10m", "license": "CC0-1.0", "geometry": polygon()},
                },
            }
            kept_wof_off, kept_cc_off, skipped_off = stitcher.filter_supplemental_boundaries(mixed_supp, allow_osm=False)
            self.assertEqual(skipped_off, 1)
            self.assertEqual(set(kept_wof_off), {"9001"})
            self.assertEqual(set(kept_cc_off), {"XK"})

            kept_wof_on, _, skipped_on = stitcher.filter_supplemental_boundaries(mixed_supp, allow_osm=True)
            self.assertEqual(skipped_on, 0)
            self.assertEqual(set(kept_wof_on), {"9001", "9999"})

            # 5. Natural Earth Admin-0 Kosovo (ISO_A2_EH="XK") fills both `KO` and `XK` aliases
            ne_kosovo = {
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {"ISO_A2": "-99", "ISO_A2_EH": "XK", "WB_A2": "KV", "ADM0_A3": "KOS", "NAME": "Kosovo"},
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [[[20.0, 42.0], [21.5, 42.0], [21.5, 43.2], [20.0, 43.2], [20.0, 42.0]]],
                    },
                }],
            }

            class NESession:
                def get(self, url, **_kwargs):
                    return FakeResp(200, ne_kosovo if url == bf.NE_ADMIN0_URL else {"features": []})

            ne_cc: dict = {}
            added_c, _ = bf.backfill_from_natural_earth([], {}, ne_cc, session=NESession())
            self.assertEqual(added_c, 2)
            self.assertEqual(set(ne_cc), {"KO", "XK"})
            self.assertTrue(all(v["license"] == "CC0-1.0" for v in ne_cc.values()))

    def test_backfill_guards_country_inference_reuse_and_cross_country(self):
        import backfill_boundaries as bf

        def sq(x0, y0, x1, y1):
            return {"type": "Polygon", "coordinates": [[[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]]}

        admin0 = [
            {"type": "Feature", "properties": {"ISO_A2": "AA", "ISO_A2_EH": "AA"}, "geometry": sq(0, 0, 10, 10)},
            {"type": "Feature", "properties": {"ISO_A2": "-99", "ISO_A2_EH": "BB"}, "geometry": sq(10, 0, 20, 10)},
        ]
        shapes = bf.build_country_shapes(admin0)
        self.assertEqual(set(shapes), {"AA", "BB"})

        recs = [
            {"wof_id": 1, "placetype": "county", "iso_country": "", "name": "Alpha", "coords": [2.0, 2.0]},
            {"wof_id": 2, "placetype": "county", "iso_country": "", "name": "Lagoon", "coords": [20.1, 5.0]},  # just offshore of BB
            {"wof_id": 3, "placetype": "county", "iso_country": "AA", "name": "Misplaced", "coords": [15.0, 5.0]},  # tagged AA, lies in BB
            {"wof_id": 4, "placetype": "county", "iso_country": "", "name": "Nowhere", "coords": [80.0, 80.0]},
        ]
        self.assertEqual(bf.infer_missing_countries(recs, shapes), 2)
        self.assertEqual((recs[0]["iso_country"], recs[1]["iso_country"], recs[3]["iso_country"]), ("AA", "BB", ""))
        self.assertTrue(recs[0]["iso_country_inferred"])

        feats = [
            {"type": "Feature", "properties": {"name": "Some Other Name"}, "geometry": sq(1, 1, 3, 3)},
            {"type": "Feature", "properties": {"name": "Misplaced"}, "geometry": sq(14, 4, 16, 6)},
        ]
        by_wof_id: dict = {}
        # Inferred country + no name match -> spatial-only match refused for a non-curated source
        hit = bf.match_features_to_point_records(
            recs, feats, by_wof_id, source_tag="t", license_tag="CC0", target_placetypes={"county"}, country_shapes=shapes
        )
        self.assertEqual(hit, 0)
        # Misplaced (tagged AA) never receives a polygon that lies in BB
        self.assertNotIn("3", by_wof_id)

        # A curated per-country file may match spatially; the same polygon is never reused for a second record
        # Twin claims the same polygon by name after Alpha already took it via unique containment
        recs.append({"wof_id": 5, "placetype": "county", "iso_country": "AA", "name": "Some Other Name", "coords": [8.0, 8.0]})
        hit = bf.match_features_to_point_records(
            recs, feats, by_wof_id, source_tag="t", license_tag="CC0", target_placetypes={"county"},
            fixed_country="AA", country_shapes=shapes, curated=True,
        )
        self.assertEqual(hit, 1)
        self.assertEqual(set(by_wof_id), {"1"})
        self.assertTrue(by_wof_id["1"]["iso_country_inferred"])

        # Curated nearest match for an atoll point sitting in the lagoon (outside every land polygon)
        lagoon = [{"wof_id": 6, "placetype": "county", "iso_country": "AA", "name": "Atoll", "coords": [5.0, 5.03]}]
        atoll = [{"type": "Feature", "properties": {"name": "Different Spelling"}, "geometry": sq(4.9, 4.9, 5.1, 5.0)}]
        self.assertEqual(bf.match_features_to_point_records(
            lagoon, atoll, by_wof_id, source_tag="t", license_tag="CC0", target_placetypes={"county"},
            fixed_country="AA", curated=True,
        ), 1)
        self.assertEqual(by_wof_id["6"]["match_method"], "spatial_nearest")

        # A polygon outside every Natural Earth shape (an atoll NE omits) passes; one inside another country fails
        self.assertTrue(bf._mostly_inside_country(sq(40, 40, 40.1, 40.1), "AA", shapes))
        self.assertFalse(bf._mostly_inside_country(sq(14, 4, 16, 6), "AA", shapes))
        # Name folding: Latin diacritics, Arabic letter variants and administrative words
        self.assertEqual(bf.norm_place_name("Houaïlou"), bf.norm_place_name("Houailou"))
        self.assertEqual(bf.norm_place_name("الأحمدى"), bf.norm_place_name("محافظة الأحمدي"))
        self.assertTrue(bf._names_similar("matn", "el metn"))
        self.assertFalse(bf._names_similar("lib", "lae"))

        # Overlapping buffered neighbours: the point goes to the country it lies deepest inside
        near_border = [{"wof_id": 8, "placetype": "county", "iso_country": "", "name": "Edge", "coords": [10.03, 5.0]}]
        bf.infer_missing_countries(near_border, shapes)
        self.assertEqual(near_border[0]["iso_country"], "BB")
        # An islet far below the simplification tolerance still yields a country shape
        islet = bf.build_country_shapes([{"type": "Feature", "properties": {"ISO_A2_EH": "CC"}, "geometry": sq(50, 50, 50.003, 50.003)}])
        self.assertTrue(islet["CC"].covers(bf.Point(50.001, 50.001)))
        # Territories Natural Earth folds into their sovereign (GP -> FR) pass the guard inside the sovereign shape
        folded = bf.build_country_shapes([{"type": "Feature", "properties": {"ISO_A2_EH": "FR"}, "geometry": sq(30, 30, 32, 32)}])
        self.assertTrue(bf._mostly_inside_country(sq(30.5, 30.5, 31, 31), "GP", folded))
        self.assertFalse(bf._mostly_inside_country(sq(30.5, 30.5, 31, 31), "DE", folded))
        # Non-curated sources: an offshore point takes a nearby polygon only when the names match
        offshore = [
            {"wof_id": 9, "placetype": "county", "iso_country": "AA", "name": "Matn", "coords": [6.0, 6.03]},
            {"wof_id": 10, "placetype": "county", "iso_country": "AA", "name": "Unrelated", "coords": [7.0, 7.03]},
        ]
        near_feats = [
            {"type": "Feature", "properties": {"name": "El Metn"}, "geometry": sq(5.9, 5.9, 6.1, 6.0)},
            {"type": "Feature", "properties": {"name": "Something"}, "geometry": sq(6.9, 6.9, 7.1, 7.0)},
        ]
        self.assertEqual(bf.match_features_to_point_records(
            offshore, near_feats, by_wof_id, source_tag="t", license_tag="CC0", target_placetypes={"county"}, fixed_country="AA",
        ), 1)
        self.assertEqual(by_wof_id["9"]["match_method"], "spatial_nearest")
        self.assertNotIn("10", by_wof_id)
        # A substring name is not enough off-polygon ("Tarawa" vs "North Tarawa")
        atoll_rec = [{"wof_id": 11, "placetype": "county", "iso_country": "AA", "name": "Tarawa", "coords": [3.0, 8.03]}]
        self.assertEqual(bf.match_features_to_point_records(
            atoll_rec, [{"type": "Feature", "properties": {"name": "North Tarawa"}, "geometry": sq(2.9, 7.9, 3.1, 8.0)}], by_wof_id,
            source_tag="t", license_tag="CC0", target_placetypes={"county"}, fixed_country="AA",
        ), 0)
        # A curated per-country file claims empty / inferred countries through a nearby same-named polygon
        claim = [
            {"wof_id": 12, "placetype": "county", "iso_country": "BB", "iso_country_inferred": True, "name": "Coral Bay", "coords": [9.0, 9.05]},
            {"wof_id": 13, "placetype": "county", "iso_country": "", "name": "Kwajalein", "coords": [9.5, 9.05]},
            {"wof_id": 14, "placetype": "county", "iso_country": "BB", "name": "Coral Bay", "coords": [9.0, 9.05]},  # WOF-tagged: untouched
        ]
        cfeats = [
            {"type": "Feature", "properties": {"name": "Coral Bay"}, "geometry": sq(8.9, 8.9, 9.1, 9.0)},
            {"type": "Feature", "properties": {"name": "Kwajalein"}, "geometry": sq(9.4, 8.9, 9.6, 9.0)},
        ]
        self.assertEqual(bf.claim_country_by_named_feature(claim, cfeats, "AA"), 2)
        self.assertEqual([r["iso_country"] for r in claim], ["AA", "AA", "BB"])
        self.assertTrue(claim[1]["iso_country_inferred"])

        # Excluded countries are never filled
        excl_recs =[{"wof_id": 7, "placetype": "region", "iso_country": "HK", "name": "Kowloon", "coords": [2.0, 2.0]}]
        self.assertEqual(bf.match_features_to_point_records(
            excl_recs, [{"type": "Feature", "properties": {"name": "Kowloon"}, "geometry": sq(1, 1, 3, 3)}], {},
            source_tag="t", license_tag="CC0", target_placetypes={"region"}, excluded_countries={"HK"},
        ), 0)

    def test_local_dir_manifest_license_gate(self):
        import backfill_boundaries as bf

        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            fc = {"type": "FeatureCollection", "features": [
                {"type": "Feature", "properties": {"name": "Alpha"}, "geometry": polygon(0, 2)}]}
            (d / "AA_ok.geojson").write_text(json.dumps(fc), encoding="utf-8")
            (d / "BB_odbl.geojson").write_text(json.dumps(fc), encoding="utf-8")
            (d / "sources.json").write_text(json.dumps({"schema_version": 1, "files": {
                "AA_ok.geojson": {"source": "ok_src", "license": "Licence Ouverte v2.0 (Etalab)", "placetypes": ["county"]},
                "BB_odbl.geojson": {"source": "osm_src", "license": "Open Data Commons Open Database License 1.0"},
            }}), encoding="utf-8")
            recs = [
                {"wof_id": 1, "placetype": "county", "iso_country": "AA", "name": "Alpha", "coords": [1.0, 1.0]},
                {"wof_id": 2, "placetype": "county", "iso_country": "BB", "name": "Alpha", "coords": [1.0, 1.0]},
            ]
            out: dict = {}
            self.assertEqual(bf.backfill_from_local_dir(d, recs, out), 1)
            self.assertEqual(out["1"]["license"], "Licence Ouverte v2.0 (Etalab)")
            self.assertEqual(out["1"]["source"], "local_permissive:ok_src")
            self.assertNotIn("2", out)

    def test_fetch_permissive_normalize_features(self):
        import fetch_permissive_boundaries as fp

        raw = [
            {"type": "Feature", "properties": {"N": "North Tarawa"}, "geometry": polygon(0, 1)},
            {"type": "Feature", "properties": {"N": "South Tarawa"}, "geometry": polygon(1, 2)},
            {"type": "Feature", "properties": {"N": "Subdivision not defined"}, "geometry": polygon(5, 6)},
            {"type": "Feature", "properties": {"N": "Pin"}, "geometry": {"type": "Point", "coordinates": [0, 0]}},
        ]
        src = {"id": "t", "iso2": "ki", "name_fields": ["N"], "exclude_name_regex": "not defined",
               "extra_dissolves": {"Tarawa": ["North Tarawa", "South Tarawa"]}}
        out = fp.normalize_features(raw, src)
        self.assertEqual([f["properties"]["name"] for f in out], ["North Tarawa", "South Tarawa", "Tarawa"])
        self.assertEqual(out[0]["properties"]["country_code"], "KI")
        self.assertAlmostEqual(shape(out[2]["geometry"]).area, shape(polygon(0, 1)).area + shape(polygon(1, 2)).area)
        with self.assertRaises(ValueError):
            fp.normalize_features(raw, {**src, "extra_dissolves": {"X": ["Missing"]}})
        merged = fp.normalize_features(raw[:2], {"id": "t", "iso2": "GP", "name_fields": ["N"], "dissolve_name": "Guadeloupe"})
        self.assertEqual([f["properties"]["name"] for f in merged], ["Guadeloupe"])

    def test_shapefile_lite_reads_polygons_and_reprojects(self):
        import struct
        import shapefile_lite as shp

        # Web Mercator and UTM inverse projections land on known coordinates
        lon, lat = shp._web_mercator_inverse(-13358338.895192828, 2273030.926987689)
        self.assertAlmostEqual(lon, -120.0, places=6)
        self.assertAlmostEqual(lat, 20.0, places=6)
        utm6s = shp.transformer_from_prj(
            'PROJCS["RGPF_UTM_Zone_6S",GEOGCS["GCS_RGPF",DATUM["D_RGPF",SPHEROID["GRS_1980",6378137.0,298.257222101]]],'
            'PROJECTION["Transverse_Mercator"],PARAMETER["False_Easting",500000.0],PARAMETER["False_Northing",10000000.0],'
            'PARAMETER["Central_Meridian",-147.0],PARAMETER["Scale_Factor",0.9996],PARAMETER["Latitude_Of_Origin",0.0]]'
        )
        lon, lat = utm6s(500000.0, 10000000.0 - 1990000.0)  # due south of the zone origin
        self.assertAlmostEqual(lon, -147.0, places=6)
        self.assertAlmostEqual(lat, -18.0, delta=0.01)
        with self.assertRaises(ValueError):
            shp.transformer_from_prj('PROJCS["Lambert",GEOGCS["GCS_Tokyo",DATUM["D_Tokyo"]],PROJECTION["Lambert_Conformal_Conic"]]')

        # Hand-built shapefile: one polygon (clockwise outer ring + counter-clockwise hole) and a .dbf name field
        outer = [(0.0, 0.0), (0.0, 4.0), (4.0, 4.0), (4.0, 0.0), (0.0, 0.0)]
        hole = [(1.0, 1.0), (2.0, 1.0), (2.0, 2.0), (1.0, 2.0), (1.0, 1.0)]
        pts = outer + hole
        content = struct.pack("<i4d", 5, 0, 0, 4, 4) + struct.pack("<ii", 2, len(pts)) + struct.pack("<2i", 0, len(outer))
        content += b"".join(struct.pack("<2d", x, y) for x, y in pts)
        rec = struct.pack(">ii", 1, len(content) // 2) + content
        header = struct.pack(">i5ii", 9994, 0, 0, 0, 0, 0, (100 + len(rec)) // 2) + struct.pack("<ii4d4d", 1000, 5, 0, 0, 4, 4, 0, 0, 0, 0)
        name = "Île".encode("utf-8")
        dbf_fields = struct.pack("<11sc4xBB14x", b"NAME", b"C", 10, 0)
        dbf_header = struct.pack("<BBBBIHH20x", 3, 26, 1, 1, 1, 32 + 32 + 1, 1 + 10)
        dbf = dbf_header + dbf_fields + b"\x0d" + b" " + name.ljust(10, b" ") + b"\x1a"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "t"
            base.with_suffix(".shp").write_bytes(header + rec)
            base.with_suffix(".dbf").write_bytes(dbf)
            base.with_suffix(".cpg").write_text("UTF-8", encoding="ascii")
            feats = list(shp.read_shapefile(base.with_suffix(".shp")))
        self.assertEqual(len(feats), 1)
        self.assertEqual(feats[0]["properties"]["NAME"], "Île")
        g = feats[0]["geometry"]
        self.assertEqual(g["type"], "Polygon")
        self.assertEqual(len(g["coordinates"]), 2)  # hole attached to its outer ring

    def test_stitcher_cascades_fallback_for_partially_backfilled_countries(self):
        def rec(wid, placetype, country, geom, hierarchy=None, name=None):
            return {"type": "Feature", "properties": {
                "wof:id": wid, "wof:placetype": placetype, "wof:name": name or f"N{wid}", "iso:country": country,
                "wof:hierarchy": [hierarchy or {}]}, "geometry": geom}

        def sq(x0, y0, x1, y1):
            return {"type": "Polygon", "coordinates": [[[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]]}

        point = {"type": "Point", "coordinates": [0.5, 0.5]}
        records = [
            rec(100, "country", "AA", sq(0, 0, 4, 2)),
            rec(10, "region", "AA", sq(0, 0, 2, 2), {"country_id": 100}),
            rec(11, "region", "AA", sq(2, 0, 4, 2), {"country_id": 100}),
            # Point-only county inside region 10 (backfilled), empty-country county elsewhere in region 11
            rec(1, "county", "AA", point, {"region_id": 10, "country_id": 100}),
            rec(2, "county", "", {"type": "Point", "coordinates": [3.5, 1.5]}, {}, name="Inferred"),
            # A country without any supplemental data keeps the old single-level fallback
            rec(200, "country", "CC", sq(10, 0, 12, 2)),
            rec(20, "region", "CC", sq(10, 0, 12, 2), {"country_id": 200}),
        ]
        supp = {"by_wof_id": {
            "1": {"wof_id": 1, "iso_country": "AA", "source": "geoboundaries:x", "license": "CC0", "geometry": sq(0, 0, 1, 1)},
            "2": {"wof_id": 2, "iso_country": "AA", "iso_country_inferred": True, "source": "local_permissive:y",
                  "license": "Public Domain", "geometry": sq(3, 1, 4, 2)},
        }, "by_country": {}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tar_path = root / "wof.tar"
            with tarfile.open(tar_path, "w") as archive:
                for i, r in enumerate(records):
                    raw = json.dumps(r).encode()
                    member = tarfile.TarInfo(f"{i}.geojson")
                    member.size = len(raw)
                    archive.addfile(member, io.BytesIO(raw))
            (root / "supp.json").write_text(json.dumps(supp), encoding="utf-8")
            (root / "config.json").write_text(json.dumps({
                "compliance": {"mandatory_excluded_countries": [], "source_switches": {"osm": False}},
                "custom_overlays": [], "stitcher": {"output_geojson_path": "out.geojson"},
            }), encoding="utf-8")
            out = root / "out.geojson"
            argv = ["stitcher.py", "--config", str(root / "config.json"), "--root", str(root), "--wof-source", str(tar_path),
                    "--output", str(out), "--supplemental-boundaries", str(root / "supp.json"),
                    "--fallback-missing-counties", "--repair-wof"]
            with patch.object(sys, "argv", argv):
                stitcher.main()
            feats = list(geojson_features(out))
        by_sid = {f["properties"]["stable_id"]: f for f in feats}
        # Both backfilled counties are emitted; the empty-country one is attributed to AA
        self.assertIn("wof_1", by_sid)
        self.assertIn("wof_2", by_sid)
        self.assertEqual(by_sid["wof_2"]["properties"]["adm0"]["code"], "AA")
        # Regions are emitted as residuals around the counties, so AA has no holes and no overlaps
        aa = [shape(f["geometry"]) for f in feats if f["properties"]["adm0"]["code"] == "AA"]
        self.assertAlmostEqual(sum(g.area for g in aa), 8.0, places=6)
        self.assertAlmostEqual(unary_union(aa).area, 8.0, places=6)
        self.assertAlmostEqual(shape(by_sid["wof_10"]["geometry"]).area, 3.0, places=6)
        self.assertAlmostEqual(shape(by_sid["wof_11"]["geometry"]).area, 3.0, places=6)
        self.assertNotIn("COUNTRY_AA", by_sid)  # fully covered by counties + regions: only slivers would remain
        # CC (no supplemental data) still falls back to its region only
        self.assertIn("wof_20", by_sid)
        self.assertNotIn("COUNTRY_CC", by_sid)

    def test_residual_geometry_drops_slivers(self):
        region = {"type": "Polygon", "coordinates": [[[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]]]}
        covered = shape({"type": "Polygon", "coordinates": [[[0, 0], [2, 0], [2, 1.9999], [0, 1.9999], [0, 0]]]})
        self.assertIsNone(stitcher.residual_geometry(region, covered))
        half = shape({"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 2], [0, 2], [0, 0]]]})
        rest = stitcher.residual_geometry(region, half)
        self.assertAlmostEqual(shape(rest).area, 2.0, places=6)

    def test_i18n_osm_and_dr5hn_switches_and_permissive_fallbacks(self):
        import subprocess
        from i18n import db_manager

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "switch_test.db"
            cfg_path = ROOT / "i18n" / "config.json"
            conn = db_manager.open_db(db_path)
            try:
                cfg, lang_rules = db_manager.sync_config_to_db(conn, cfg_path)
                # Default config has both ODbL sources switched OFF
                default_sw = db_manager.resolve_source_switches(cfg)
                self.assertEqual(default_sw, {"osm": False, "dr5hn": False})

                now = db_manager.utc_now()
                conn.execute(
                    "INSERT INTO entities(stable_id, level, country_code, parent_id, en_default, local_default, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("COUNTRY_FR", "adm0", "FR", None, "France", "France", now),
                )
                conn.execute(
                    "INSERT INTO entities(stable_id, level, country_code, parent_id, en_default, local_default, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("wof_555", "adm3", "FR", "COUNTRY_FR", "Testville", "Testville", now),
                )
                db_manager.upsert_identifier(conn, "COUNTRY_FR", "iso3166_1_a2", "FR", "wof")
                db_manager.upsert_identifier(conn, "wof_555", "iso3166_2", "FR-OSM", "osm")
                db_manager.upsert_translation(conn, "COUNTRY_FR", "zh", "cldr", "法国", lang_rules, now)
                db_manager.upsert_translation(conn, "wof_555", "zh", "dr5hn", "德尔五译名", lang_rules, now)
                db_manager.upsert_translation(conn, "wof_555", "zh", "osm", "奥斯姆译名", lang_rules, now)
                db_manager.upsert_translation(conn, "wof_555", "zh", "wof", "沃夫宽松译名", lang_rules, now)
                conn.commit()

                # (A) Default switches OFF -> ignores dr5hn & osm, selects permissive wof, omits osm ISO identifier
                db_manager.resolve_all(conn, switches={"osm": False, "dr5hn": False})
                zh_off, src_off = conn.execute(
                    "SELECT final_name, chosen_source FROM resolved_names WHERE stable_id='wof_555' AND lang_code='zh'"
                ).fetchone()
                self.assertEqual((zh_off, src_off), ("沃夫宽松译名", "wof"))
                out_off = root / "packs_off"
                db_manager.export_runtime_packs(conn, out_off, switches={"osm": False, "dr5hn": False})
                idx_off = json.loads((out_off / "entities_index.json").read_text(encoding="utf-8"))
                self.assertNotIn("iso", idx_off["entities"]["wof_555"])

                # (B) Toggle OSM ON -> selects osm and exports osm ISO identifier without re-ingesting
                db_manager.resolve_all(conn, switches={"osm": True, "dr5hn": False})
                zh_osm, src_osm = conn.execute(
                    "SELECT final_name, chosen_source FROM resolved_names WHERE stable_id='wof_555' AND lang_code='zh'"
                ).fetchone()
                self.assertEqual((zh_osm, src_osm), ("奥斯姆译名", "osm"))
                out_osm = root / "packs_osm"
                db_manager.export_runtime_packs(conn, out_osm, switches={"osm": True, "dr5hn": False})
                idx_osm = json.loads((out_osm / "entities_index.json").read_text(encoding="utf-8"))
                self.assertEqual(idx_osm["entities"]["wof_555"]["iso"], "FR-OSM")

                # (C) Toggle dr5hn ON -> dr5hn (priority 45) beats osm (priority 50)
                db_manager.resolve_all(conn, switches={"osm": True, "dr5hn": True})
                zh_dr, src_dr = conn.execute(
                    "SELECT final_name, chosen_source FROM resolved_names WHERE stable_id='wof_555' AND lang_code='zh'"
                ).fetchone()
                self.assertEqual((zh_dr, src_dr), ("德尔五译名", "dr5hn"))

                # (D) Physical purge removes disabled source rows cleanly
                purged = db_manager.purge_disabled_sources(conn, {"osm": False, "dr5hn": False})
                self.assertEqual(purged["deleted_translations"], 2)
                self.assertEqual(purged["deleted_identifiers"], 1)
            finally:
                conn.close()

            # (E) CLI scripts skip cleanly with exit 0 when switches are off
            sample_gj = ROOT / "data/sample/sample.geojson"
            p_osm = subprocess.run(
                [sys.executable, str(ROOT / "i18n/osm_enricher.py"), "--input", str(sample_gj), "--db", str(db_path)],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(p_osm.returncode, 0, p_osm.stderr)
            self.assertIn("[SKIP]", p_osm.stdout)

            p_dr = subprocess.run(
                [sys.executable, str(ROOT / "i18n/ingest_dr5hn.py"), "--db", str(db_path)],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(p_dr.returncode, 0, p_dr.stderr)
            self.assertIn("[SKIP]", p_dr.stdout)


if __name__ == "__main__":
    unittest.main()
