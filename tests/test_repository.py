"""Small public reference data and documentation checks. Standard library only."""

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "validation" / "results"


def result(name):
    return json.loads((RESULTS / name).read_text(encoding="utf-8"))


class RepositoryTests(unittest.TestCase):
    def test_document_links(self):
        for doc in [ROOT / "README.md", *(ROOT / "docs").glob("*.md")]:
            links = re.findall(r"\]\(([^)]+)\)", doc.read_text(encoding="utf-8"))
            for link in links:
                if link.startswith(("https://", "http://", "#")):
                    continue
                with self.subTest(doc=doc.name, link=link):
                    target = (doc.parent / link.split("#", 1)[0]).resolve()
                    self.assertTrue(target.is_relative_to(ROOT))
                    self.assertTrue(target.is_file())

    def test_original_counts(self):
        source = result("idw-sites.json")
        classes = [v["classes"] for v in source["files"].values()]
        self.assertEqual(len(classes), 4)
        self.assertEqual(sum(sum(c.values()) for c in classes), 234_672_435)
        reference = result("gmt-05m.json")
        self.assertEqual(sum(c["2"] for c in classes), reference["ground_points"])
        self.assertEqual(source["coverage"]["0.5"]["ground"], reference["ground"])

    def test_reference_grid_and_coverage(self):
        r = result("gmt-05m.json")
        self.assertEqual(
            (r["method"], r["resolution_m"], r["max_edge_m"]), ("gmt triangulate", 0.5, None)
        )
        self.assertEqual(
            (r["width"], r["height"], r["left"], r["top"]), (7002, 4877, -71500.5, 14438)
        )
        self.assertEqual(r["common"] + r["outside_dsm"], r["valid"])
        self.assertEqual(r["common"] + r["dsm_only"], r["dsm"])
        self.assertLessEqual(r["valid"] + r["dsm_only"], r["width"] * r["height"])
        self.assertLessEqual(r["above_1m_no_ground"], r["above_1m"])
        self.assertLessEqual(r["above_1m"], r["above"])
        self.assertLessEqual(r["above"], r["common"])
        self.assertEqual(set(r["sites"]), set("ABCD"))
        for site in r["sites"].values():
            self.assertLessEqual(site["above"], min(site["tin"], site["dsm"]))
            self.assertLessEqual(max(site["tin"], site["dsm"]), 40_000)

    def test_saitama_clipping_results(self):
        original = result("gmt-05m.json")
        step = original["resolution_m"]
        grid = {
            "crs": "EPSG:6677",
            "width": original["width"],
            "height": original["height"],
            "transform": [step, 0, original["left"], 0, -step, original["top"]],
        }
        for area, inside, removed in (
            ("11", 34_119_637, {"dem": 0, "dsm": 0}),
            ("11362", 21_004_322, {"dem": 3_689_796, "dsm": 2_557_546}),
        ):
            with self.subTest(area=area):
                report = result(f"clip-{area}.json")
                self.assertEqual(report["grid"], grid)
                self.assertEqual(report["rule"], "pixel center")
                self.assertEqual(report["inside_cells"], inside)
                selection = report["n03"]
                self.assertEqual(selection["prefectures"], ["11"])
                self.assertEqual(selection["municipalities"], [] if area == "11" else [area])
                self.assertIn("11362", selection["selected_codes"])
                self.assertTrue(all(c.startswith(area) for c in selection["selected_codes"]))
                for product, key in (("dem", "valid"), ("dsm", "dsm")):
                    counts = report["products"][product]
                    self.assertEqual(counts["before"], original[key])
                    self.assertEqual(counts["removed"], removed[product])
                    self.assertEqual(counts["after"], original[key] - removed[product])
                    self.assertLessEqual(counts["after"], inside)

    def test_reference_commands(self):
        cmds = result("gmt-commands.json")
        self.assertEqual(
            [cmd[0] for cmd in cmds], ["gmt", "gdal_translate", "gdalbuildvrt", "gdalwarp"]
        )
        self.assertEqual(cmds[0][1], "triangulate")
        self.assertIn("-I0.5", cmds[0])
        self.assertIn("-E-9999", cmds[0])
        self.assertIn("-i1,2,3", cmds[0])
        self.assertIn("-N", cmds[0])
        self.assertIn("-bo3I", cmds[0])
        self.assertIn("-R-71500/-68000/12000/14437.5", cmds[0])
        tr = cmds[-1].index("-tr")
        self.assertEqual(cmds[-1][tr + 1 : tr + 6], ["0.5", "0.5", "-tap", "-r", "bilinear"])

    def test_minano_southern_boundary(self):
        r = result("gmt-south.json")
        clip = result("clip-11362.json")
        original = result("gmt-05m.json")
        self.assertEqual((r["grid"], r["n03"]), (clip["grid"], clip["n03"]))
        self.assertEqual(r["ground_points"]["four"], original["ground_points"])
        self.assertEqual(sum(r["ground_points"].values()), 32_159_155)
        self.assertEqual(r["before_clipping"]["four"]["above_1m"], original["above_1m"])
        self.assertEqual(r["town"]["four"]["valid"], clip["products"]["dem"]["after"])
        self.assertEqual(
            r["town"]["six"]["valid"] - r["town"]["four"]["valid"], r["gained"] - r["lost"]
        )
        for area in ("town", "south_row"):
            four, six = r[area]["four"], r[area]["six"]
            self.assertEqual(four["inside"], six["inside"])
            self.assertEqual(four["above_1m"] - six["above_1m"], 115)
            for data in (four, six):
                self.assertEqual(data["missing"] + data["valid"], data["inside"])
                self.assertLessEqual(data["above"], data["common"])
        row = r["south_row"]
        self.assertEqual((row["four"]["missing"], row["six"]["missing"]), (88, 2))
        self.assertEqual((row["four"]["above_1m"], row["six"]["above_1m"]), (115, 0))
        self.assertEqual(r["south_y_m"], 12000.25)
        self.assertEqual(len(r["sites_above_10m"]), 4)
        for site in r["sites_above_10m"]:
            self.assertEqual(site["y"], r["south_y_m"])
            self.assertTrue(site["tin_edge"])
            self.assertGreater(site["four_m"] - site["dsm_m"], 10)
            self.assertLess(site["six_m"], site["dsm_m"])
        qa = r["tin_edge"]
        self.assertLessEqual(qa["marked"], original["tin_edge_cells"])
        self.assertEqual(qa["south_marked_above_1m"], row["four"]["above_1m"])
        self.assertLess(qa["max_unmarked_change_m"], 0.1)
        for item in qa["absolute_dem_changes"]:
            if item["threshold_m"] >= 0.1:
                self.assertEqual(item["marked"], item["changed"])

    def test_tokyo_workflow(self):
        data = result("tokyo-workflow.json")
        original, many = data["original"], data["subdivided"]
        self.assertEqual((original["input"]["files"], many["input"]["files"]), (20, 310))
        for sample in (original, many):
            self.assertEqual(sample["input"]["points"], 118_354_472)
            self.assertEqual(sample["input"]["ground"], 25_045_004)
            self.assertTrue(sample["shared_nodes"]["passed"])
            self.assertFalse(sample["without_reference"]["passed"])
        trial = original["without_reference"]
        self.assertEqual(trial["checked_cells"], 9_600_000)
        self.assertEqual(trial["dem"]["changed"], 4)
        self.assertEqual(trial["duplicate_xy"]["detected"], 4)
        self.assertEqual(trial["duplicate_xy"]["flagged"], 8)
        self.assertEqual(trial["duplicate_xy"]["range_errors"], 0)
        self.assertEqual(original["duplicate_xy"]["conflicting_xy"], 3)
        self.assertEqual(original["rounds"]["processed_per_round"], [20, 1, 1])
        self.assertEqual(original["radius_2"]["unresolved"], 1)
        self.assertEqual(len(original["resume_radius_3"]["rebuilt"]), 2)
        self.assertTrue(original["resume_radius_3"]["verified"])
        self.assertEqual(many["without_reference"]["dem"]["lost"], 11_337)
        self.assertEqual(many["hull_before"]["missing_inside_hull"], 11_337)
        self.assertEqual(many["hull_after"]["missing_inside_hull"], 0)
        self.assertEqual(many["without_reference"]["dem"]["changed"], 985)
        self.assertEqual(many["rounds"]["max_radius_used"], 7)
        self.assertEqual(many["unchanged_resume"], {"reuse": 1240})
        self.assertEqual(sum(many["radius_counts"].values()), 310)
        self.assertEqual(many["with_reference"], many["with_reference_resumed"])
        self.assertEqual(many["with_reference_resumed"]["excluded_cells"], 300_000)
        self.assertEqual(
            many["with_reference_resumed"]["excluded_valid_in_reference"]["dem"], 181_516
        )
        for verified in (
            original["with_reference"],
            original["minimum_z"],
            many["with_reference_resumed"],
        ):
            self.assertTrue(verified["passed"])
            self.assertEqual(verified["checked_cells"] + verified["excluded_cells"], 9_600_000)
            self.assertLessEqual(verified["dem"]["max_abs"], data["tolerance_m"])
            self.assertEqual(verified["dem"]["lost"] + verified["dem"]["extra"], 0)

    def test_tokyo_seam_results(self):
        r = result("gmt-seams.json")
        self.assertEqual((r["input"]["points"], r["input"]["ground"]), (118_354_472, 25_045_004))
        for method, lost in (("single", 342_920), ("shift0", 98_185), ("shift100", 1092)):
            stats = r[method]["common"]
            self.assertEqual((stats["cells"], stats["lost"], stats["extra"]), (2200**2, lost, 0))
        self.assertEqual(len(r["edge_errors"]), 3)
        affected = {name for pair in r["edge_errors"] for name in pair.split("/")}
        self.assertEqual(set(r["retried"]), affected)
        self.assertEqual(sorted(r["retried"].values()), [9, 9, 12, 12, 12, 16])
        self.assertEqual(r["shift100"]["seams"]["lost"], 44)
        self.assertEqual(r["expanded"]["seams"]["cells"], 23_976)
        self.assertEqual(r["expanded"]["extent"]["cells"], 12 * 800 * 600)
        for stats in r["expanded"].values():
            self.assertEqual(stats["lost"] + stats["extra"] + stats["changed"], 0)
            self.assertLessEqual(stats["max_abs_m"], 0.0001)

    def test_adaptive_boundaries_and_missing_sheets(self):
        r = result("gmt-layout.json")
        for key, size, errors in (("full", 20, 4), ("hole", 19, 325), ("notch", 17, 12)):
            with self.subTest(layout=key):
                case = r[key]
                self.assertTrue(case["passed"])
                self.assertEqual(case["scope"], "all_cells")
                self.assertEqual(case["output_sheets"], size)
                self.assertEqual(size + len(case["excluded"]), 20)
                self.assertEqual((case["unassigned"], case["duplicates"]), (0, 0))
                self.assertEqual(case["cells"], 800 * 600 * size)
                before = case["rounds"][0]["reference_errors"]
                self.assertEqual(sum(s["changed"] for s in before.values()), errors)
                self.assertEqual(set(case["rounds"][1]["retried"]), set(before))
                after = case["final"]
                self.assertEqual(after["cells"], case["cells"])
                self.assertEqual(after["lost"] + after["extra"] + after["changed"], 0)
                self.assertLessEqual(after["max_abs_m"], 0.0001)
        local = r["local"]
        self.assertEqual(local["scope"], "shared_nodes_only")
        self.assertNotIn("final", local)
        self.assertEqual(local["rounds"][0]["edge_errors"], {})
        self.assertEqual(
            local["independent_check_after_run"][0], r["full"]["rounds"][0]["reference_errors"]
        )

    def test_clipped_sheets_and_decoded_tiles(self):
        r = result("clip-tiles.json")
        one = result("clip-11362.json")
        self.assertEqual(r["n03"], one["n03"])
        self.assertEqual(r["n03_source"]["version"], "20260101")
        self.assertEqual(sum(r["categories"].values()), r["sheets"])
        self.assertEqual(r["sheets"], 1024)
        self.assertEqual(r["qa"]["cells"], one["grid"]["width"] * one["grid"]["height"])
        for product in ("dem", "dsm"):
            item = r[product]
            self.assertEqual(item["cells"], r["qa"]["cells"])
            self.assertEqual(item["all_nodata"], r["categories"]["outside"])
            for metric in ("before", "after", "removed"):
                self.assertEqual(item[metric], one["products"][product][metric])
            formats = r["tiles"][product]
            self.assertEqual(sum(f["tiles"] for f in formats.values()), 926)
            for name, data in formats.items():
                size = 256 if name == "gsidem" else 512
                self.assertEqual(data["pixels"], data["tiles"] * size**2)
                self.assertTrue(0 < data["valid"] <= data["pixels"])

    def test_workflow_reference_surfaces_and_tile_counts(self):
        data = result("workflow.json")
        legacy = result("clip-tiles.json")
        self.assertEqual(data["dem2tiles_commit"], legacy["dem2tiles_commit"])
        self.assertEqual(data["town"], "11362")
        full = data["saitama_with_margin"]
        self.assertEqual(full["town_tiles_vs_legacy"], legacy["tiles"])
        self.assertEqual(full["grid"], result("clip-11362.json")["grid"])
        self.assertEqual(full["files"], ["09jc521", "09jc523", "09jc522", "09jc524"])
        self.assertEqual(full["points"], 234_672_435)
        core = data["saitama"]
        self.assertEqual(core["files"], full["files"])
        self.assertEqual(core["points"], full["points"])
        for product in ("dem", "dsm"):
            parts = core["town_tiles_vs_single"][product]
            self.assertEqual(sum(v["tiles"] for v in parts.values()), 926)
        for area, key, margin in (
            (core, "vs_single", 0),
            (core, "single_vs_legacy_core", 0),
            (full, "vs_legacy", 1),
            (data["tokyo"], "vs_single", 0),
        ):
            grid, stats = area["grid"], area[key]
            self.assertEqual(area["grid_margin"], margin)
            self.assertEqual(stats["cells"], grid["width"] * grid["height"])
            self.assertEqual(area["seams"]["cells"], stats["cells"])
            self.assertEqual(area["seams"]["max_abs_m"], 0)
            self.assertTrue({"dem", "dsm"} <= set(stats["layers"]))
            self.assertEqual(stats["lost"] + stats["extra"] + stats["different"], 0)

    def test_dem2tiles_results(self):
        r = result("dem2tiles.json")
        self.assertEqual(r["saitama"]["dem_1024"]["inputs"], 1024)
        self.assertEqual(r["tokyo"]["dem"]["inputs"], 12)
        for region, product, comparison, total in (
            ("saitama", "dem", "dem_1024", 1046),
            ("tokyo", "dem", "reference", 299),
        ):
            a, b = r[region][product], r[region][comparison]
            self.assertEqual(a["rgb_z17"], b["rgb_z17"])
            self.assertEqual(a["terrarium_vs_gsidem"], b["terrarium_vs_gsidem"])
            self.assertEqual(sum(k["tiles"] for k in a["formats"].values()), total)
            for key in ("mapbox", "terrarium", "gsidem"):
                self.assertEqual(a["formats"][key]["tiles"], b["formats"][key]["tiles"])
        for region in ("saitama", "minano", "tokyo"):
            for report in r[region].values():
                rgb = report["rgb_z17"]
                comparison = report["terrarium_vs_gsidem"]
                self.assertEqual(comparison["common"] + comparison["rgb_only"], rgb["valid"])
                self.assertLessEqual(comparison["over_10cm"], comparison["common"])
                self.assertGreater(rgb["valid"], 0)
                self.assertLessEqual(rgb["max_abs_m"]["mapbox"], 0.05)
                self.assertLessEqual(rgb["max_abs_m"]["terrarium"], 1 / 256)
                self.assertLessEqual(report["max_rgb_difference_m"], 0.1)
                for kind, f in report["formats"].items():
                    first = 6 if region == "tokyo" and kind != "gsidem" else 5
                    self.assertEqual(f["min_zoom"], first)
                    self.assertLessEqual(
                        f["common"] + f["source_only"] + f["tile_only"], report["samples"]
                    )
                    self.assertLessEqual(f["median_abs_m"], f["p95_abs_m"])
                    self.assertLessEqual(f["p95_abs_m"], f["max_abs_m"])
