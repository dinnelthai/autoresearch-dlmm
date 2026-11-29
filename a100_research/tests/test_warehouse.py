"""Warehouse validation, tamper detection, causality, segmentation, and quote-decimals tests."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

import pyarrow as pa
import pyarrow.parquet as pq

from a100_research.synthetic import DEFAULT_POOL, generate_synthetic_study
from a100_research.warehouse import (
    discover_studies,
    load_catalog,
    load_pool_dataset,
    resolve_selection,
    split_chronological,
    stage_to_cache,
    verify_revision,
)


class WarehouseTests(unittest.TestCase):
    def test_discover_verify_stage_and_load(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            study_dir = generate_synthetic_study(root, days=2, snapshots_per_day=30)
            studies = discover_studies(root)
            self.assertEqual(len(studies), 1)
            self.assertEqual(studies[0]["study"], "study-synthetic-0001")
            self.assertEqual(studies[0]["pools"], [DEFAULT_POOL])

            cat = load_catalog(study_dir)
            sel = resolve_selection(study_dir, cat)
            self.assertEqual(len(sel), 2)
            for s in sel:
                m = verify_revision(study_dir, s["pool"], s["day"], s["revision"], verify_hashes=True)
                self.assertFalse(m["exactReplayReady"])

            cache_dir = root / "nvme_cache"
            ds = load_pool_dataset(study_dir, DEFAULT_POOL, cache_dir=cache_dir)
            self.assertEqual(ds.audit["snapshotCount"], 60)
            self.assertEqual(ds.quote_symbol, "SOL")
            self.assertEqual(ds.audit["feeStateCoverageRatio"], 1.0)
            self.assertTrue((cache_dir / study_dir.name / "catalog.json").is_file())

    def test_tamper_detection_fails_sha256(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            study_dir = generate_synthetic_study(root, days=1, snapshots_per_day=10)
            cat = load_catalog(study_dir)
            rev = cat["revisions"][0]
            pq_file = study_dir / rev["pool"] / rev["day"] / rev["revision"] / "swaps.parquet"
            raw_bytes = pq_file.read_bytes()
            # Flip one byte in the middle of the parquet file
            corrupted = bytearray(raw_bytes)
            corrupted[len(corrupted) // 2] ^= 0xFF
            pq_file.write_bytes(bytes(corrupted))
            with self.assertRaises(ValueError) as ctx:
                verify_revision(study_dir, rev["pool"], rev["day"], rev["revision"], verify_hashes=True)
            self.assertIn("PARQUET_SHA256_MISMATCH", str(ctx.exception))

    def test_duplicate_selection_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            study_dir = generate_synthetic_study(root, days=1, snapshots_per_day=10)
            cat = load_catalog(study_dir)
            rev = cat["revisions"][0]
            sel_path = root / "dup_sel.json"
            sel_path.write_text(
                json.dumps(
                    [
                        {"pool": rev["pool"], "day": rev["day"], "revision": rev["revision"]},
                        {"pool": rev["pool"], "day": rev["day"], "revision": rev["revision"]},
                    ]
                )
            )
            with self.assertRaises(ValueError) as ctx:
                resolve_selection(study_dir, cat, selection_path=sel_path)
            self.assertIn("DUPLICATE_POOL_DAY", str(ctx.exception))

    def test_pool_intervals_and_causality_and_usdc_decimals(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            usdc_mint = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
            study_dir = generate_synthetic_study(
                root,
                days=2,
                snapshots_per_day=20,
                mint_y=usdc_mint,
                decimals_x=9,
                decimals_y=6,
            )
            # Inject dynamicPools + poolIntervals splitting day 1 and day 2 with an inactive gap
            cat_path = study_dir / "catalog.json"
            cat = json.loads(cat_path.read_text())
            day1_start = cat["startedMs"]
            day2_start = day1_start + 86_400_000
            cat["dynamicPools"] = True
            cat["poolIntervals"] = [
                {"id": 1, "pool": DEFAULT_POOL, "entered_ms": day1_start, "exit_ms": day1_start + 200_000},
                {"id": 2, "pool": DEFAULT_POOL, "entered_ms": day2_start, "exit_ms": day2_start + 200_000},
            ]
            cat_path.write_text(json.dumps(cat))

            ds = load_pool_dataset(study_dir, DEFAULT_POOL)
            self.assertEqual(ds.quote_symbol, "USDC")
            self.assertEqual(ds.decimals_y, 6)
            self.assertEqual(len(ds.segments), 2)
            # First snapshot has only its own slot swap (12.0 USDC), no future swaps leaked
            s0 = ds.segments[0].snapshots[0]
            self.assertAlmostEqual(s0.flow_y, 12.0, places=6)
            # Split preserves strict chronological ordering
            tr, va, te = split_chronological(ds, purge_seconds=15)
            if tr and va:
                self.assertLess(tr[-1].end_t, va[0].start_t)
            if va and te:
                self.assertLess(va[-1].end_t, te[0].start_t)


if __name__ == "__main__":
    unittest.main()
