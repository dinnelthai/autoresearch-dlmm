"""Tests for local data/live & data/raw -> A100 Parquet warehouse bridge and preflight check."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch
import unittest

from a100_research.cli import run_pipeline
from a100_research.live_bridge import export_live_to_warehouse, preflight_live_environment
from a100_research.schemas import IDL_BLOB
from a100_research.warehouse import discover_studies, load_pool_dataset

Q64 = 1 << 64


def _make_decoded_snapshot(pool: str, mint_x: str, mint_y: str, slot: int, active_id: int, step_idx: int) -> dict:
    raw_hash = hashlib.sha256(f"{pool}:{slot}".encode()).hexdigest()
    bins = []
    for bid in range(-35, 35):
        px_q64 = int(round(((1.01 ** bid) * 0.001) * Q64 * (10 ** (9 - 6))))
        ax = 0 if bid < active_id else (10_000_000_000 if bid > active_id else 5_000_000_000)
        ay = 15_000_000_000 if bid < active_id else (0 if bid > active_id else 5_000_000_000)
        bins.append(
            {
                "binId": bid,
                "amountXRaw": str(ax),
                "amountYRaw": str(ay),
                "priceQ64Raw": str(max(1, px_q64)),
                "liquiditySupplyRaw": str(200 * Q64),
                "feeXPerTokenRaw": str(step_idx * (Q64 // 200)),
                "feeYPerTokenRaw": str(step_idx * (Q64 // 200)),
                "openOrderAmountRaw": None,
                "totalProcessingOrderAmountRaw": None,
                "processedOrderRemainingAmountRaw": None,
            }
        )
    identity = {
        "sdkCommit": "1532e540db41ac405dbf4c5bb2ddfceaa1f98ff1",
        "idlBlob": IDL_BLOB,
        "slot": slot,
        "rawHash": raw_hash,
        "pool": pool,
        "mintX": mint_x,
        "mintY": mint_y,
        "activeId": active_id,
        "binStep": 100,
        "status": "IDENTITY_CHECKED_UNVERIFIED",
        "orientation": "MEME_X_SOL_Y",
        "sides": [{"mint": mint_x, "decimals": 6}, {"mint": mint_y, "decimals": 9}],
    }
    bins_report = {
        **identity,
        "status": "BITMAP_COVERAGE_CHECKED_UNVERIFIED",
        "coverage": {"expected": 1, "decoded": 1, "missing": 0, "unsupported": 0},
        "arrays": [{"index": 0, "address": "B" * 44, "version": 2, "lowerBinId": -35, "upperBinId": 34, "bins": bins}],
    }
    fee_state = {
        "static": {
            "base_factor": "10000",
            "base_fee_power_factor": "0",
            "variable_fee_control": "40000",
            "protocol_share": "500",
        },
        "variable": {"volatility_accumulator": "80"},
    }
    return {"identity": identity, "bins": bins_report, "feeState": fee_state, "rawHash": raw_hash}


class LiveBridgeTests(unittest.TestCase):
    def test_export_live_captures_and_run_a100_pipeline_end_to_end(self) -> None:
        pool = "HKfE9AfRahft9ZLzGPeigNSGb19FqeauucUuqnAw2Fae"
        mint_x = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
        mint_y = "So11111111111111111111111111111111111111112"

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw_dir = root / "data" / "raw"
            live_dir = root / "data" / "live" / pool
            raw_dir.mkdir(parents=True)
            live_dir.mkdir(parents=True)

            base_dt = dt.datetime(2026, 12, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
            last_snap = None
            last_ms = 0

            # Write 2 days x 18 snapshots + causal swaps into data/raw/accounts-* and swaps-*
            for day_idx in range(2):
                day_base = base_dt + dt.timedelta(days=day_idx)
                sw_events = []
                sw_txs = []
                for i in range(18):
                    step = day_idx * 18 + i
                    slot = 100_000 + step * 10
                    obs_dt = day_base + dt.timedelta(seconds=i * 30)
                    obs_ms = int(obs_dt.timestamp() * 1000)
                    bt = int(obs_dt.timestamp())
                    active_id = (i % 3) - 1
                    dec = _make_decoded_snapshot(pool, mint_x, mint_y, slot, active_id, step)

                    acc_dir = raw_dir / f"accounts-{step:04d}"
                    acc_dir.mkdir()
                    (acc_dir / "manifest.json").write_text(
                        json.dumps(
                            {
                                "schemaVersion": 1,
                                "commitment": "finalized",
                                "pool": pool,
                                "contextSlot": slot,
                                "receivedAt": obs_dt.isoformat().replace("+00:00", "Z"),
                                "status": "CAPTURED_UNVERIFIED",
                                "raw": {"file": "accounts.json", "sha256": dec["rawHash"]},
                            }
                        ),
                        encoding="utf-8",
                    )
                    (acc_dir / "decoded.json").write_text(json.dumps(dec), encoding="utf-8")
                    last_snap = dec
                    last_ms = obs_ms

                    sig = f"sig{step:04d}".ljust(64, "2")
                    sw_txs.append({"signature": sig, "slot": slot - 1, "txIndex": 0, "blockTime": bt - 2, "success": True, "eventCount": 1})
                    sw_events.append(
                        {
                            "id": f"{sig}:CPI:0:0",
                            "pool": pool,
                            "signature": sig,
                            "event": "Swap2Evt",
                            "direction": "Y_TO_X" if i % 2 == 0 else "X_TO_Y",
                            "swapForY": i % 2 != 0,
                            "source": "CPI",
                            "feeToken": "Y" if i % 2 == 0 else "X",
                            "amountInRaw": "8000000000" if i % 2 == 0 else "8000000000000",
                            "amountOutRaw": "8000000000000" if i % 2 == 0 else "8000000000",
                            "feeBpsFieldRaw": "10000000",
                            "protocolFeeRaw": "100000",
                            "hostFeeRaw": "0",
                            "mmFeeRaw": "20000000",
                            "amountLeftRaw": "0",
                            "limitOrderFeeRaw": "0",
                            "slot": slot - 1,
                            "txIndex": 0,
                            "eventIndex": 0,
                            "blockTime": bt - 2,
                            "outerIndex": 0,
                            "innerIndex": 0,
                            "startBinId": active_id,
                            "endBinId": active_id,
                            "feeOnInput": True,
                        }
                    )

                sw_dir = raw_dir / f"swaps-day{day_idx}"
                sw_dir.mkdir()
                (sw_dir / "manifest.json").write_text(
                    json.dumps(
                        {
                            "schemaVersion": 1,
                            "commitment": "finalized",
                            "pool": pool,
                            "position": None,
                            "status": "BOUNDED_SAMPLE_CAPTURED_UNVERIFIED",
                        }
                    ),
                    encoding="utf-8",
                )
                (sw_dir / "decoded.json").write_text(
                    json.dumps({"pool": pool, "idlBlob": IDL_BLOB, "position": None, "gaps": [], "transactions": sw_txs, "events": sw_events}),
                    encoding="utf-8",
                )

            # Also write a newer state.json snapshot to verify live state.json ingestion
            extra = _make_decoded_snapshot(pool, mint_x, mint_y, 100_500, 0, 40)
            (live_dir / "state.json").write_text(
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "pool": pool,
                        "sequence": 1,
                        "streams": {
                            "market": {
                                "status": "CAPTURED_UNVERIFIED",
                                "receivedAt": last_ms + 30_000,
                                "evidence": extra,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            warehouse_dir = root / "drive" / "datasets" / "study-live-test"
            exp = export_live_to_warehouse(repo_root=root, output_dir=warehouse_dir)
            self.assertEqual(exp["status"], "OK")
            self.assertEqual(exp["snapshotsExported"], 37)
            self.assertEqual(exp["swapsExported"], 36)
            self.assertEqual(exp["revisionsWritten"], 2)

            studies = discover_studies(root / "drive" / "datasets")
            self.assertEqual(len(studies), 1)
            ds = load_pool_dataset(Path(exp["studyRoot"]), pool=pool, verify_hashes=True)
            self.assertEqual(ds.audit["snapshotCount"], 37)
            self.assertGreater(ds.audit["feeStateCoverageRatio"], 0.99)

            res = run_pipeline(
                study_root=Path(exp["studyRoot"]),
                output_dir=root / "reports",
                pool=pool,
                device="cpu",
                max_configs=6,
                top_k=2,
                purge_seconds=30,
            )
            self.assertEqual(res["status"], "OK")
            self.assertTrue(Path(res["artifacts"]["feasibility_report"]).is_file())

    def test_preflight_redacts_rpc_credentials_and_checks_configs(self) -> None:
        pool = "HKfE9AfRahft9ZLzGPeigNSGb19FqeauucUuqnAw2Fae"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "data").mkdir()
            (root / "data" / "live-config-basket.json").write_text(json.dumps({"pool": pool}), encoding="utf-8")
            (root / "data" / "terminal-config-basket.json").write_text(json.dumps({"pool": pool, "researchPools": []}), encoding="utf-8")
            secret_rpc = "https://mainnet.helius-rpc.com/?api-key=SUPER_SECRET_KEY_12345"
            with patch.dict(os.environ, {"SOLANA_RPC_URL": secret_rpc}):
                report = preflight_live_environment(root)
            serialized = json.dumps(report)
            self.assertNotIn("SUPER_SECRET_KEY_12345", serialized)
            rpc_check = next(c for c in report["checks"] if c["id"] == "solana_rpc_env")
            self.assertTrue(rpc_check["ok"])
            self.assertEqual(rpc_check["host"], "mainnet.helius-rpc.com")


if __name__ == "__main__":
    unittest.main()
