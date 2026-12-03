"""Bridge exporter converting local research/live captures (data/raw & data/live) into A100 Parquet studies, plus preflight check."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any, Iterator
from urllib.parse import urlparse

import pyarrow as pa
import pyarrow.parquet as pq

from .schemas import HEX64_RE, IDL_BLOB, POOL_RE, SCHEMAS
from .warehouse import sha256_file, verify_revision


def _iso_to_ms(iso_str: str | None) -> int | None:
    if not iso_str or not isinstance(iso_str, str):
        return None
    s = iso_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(s)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return int(round(parsed.timestamp() * 1000.0))
    except ValueError:
        return None


def _ms_to_utc_day(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000.0, tz=dt.timezone.utc).strftime("%Y-%m-%d")


def _day_bounds_ms(day_str: str) -> tuple[int, int]:
    d = dt.datetime.strptime(day_str, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc)
    lo = int(d.timestamp() * 1000)
    return lo, lo + 86_400_000


def _idl_git_blob_sha1(path: Path) -> str:
    raw = path.read_bytes()
    h = hashlib.sha1()
    h.update(f"blob {len(raw)}\0".encode("ascii"))
    h.update(raw)
    return h.hexdigest()


def _redact_url(raw_url: str | None) -> dict[str, Any]:
    if not raw_url:
        return {"configured": False, "scheme": None, "host": None}
    try:
        u = urlparse(raw_url)
        return {
            "configured": bool(u.scheme and u.hostname),
            "scheme": u.scheme,
            "host": u.hostname,
            "isPublicMainnetDefault": u.hostname == "api.mainnet-beta.solana.com",
        }
    except Exception:
        return {"configured": False, "scheme": None, "host": None}


def preflight_live_environment(
    repo_root: Path,
    live_config_path: Path | None = None,
    terminal_config_path: Path | None = None,
) -> dict[str, Any]:
    """Read-only preflight check for ./start.sh and local -> A100 data readiness (never prints secrets)."""
    repo_root = Path(repo_root).resolve()
    data_dir = repo_root / "data"
    live_cfg_file = Path(live_config_path) if live_config_path else (data_dir / "live-config-basket.json")
    term_cfg_file = Path(terminal_config_path) if terminal_config_path else (data_dir / "terminal-config-basket.json")
    if not live_cfg_file.is_absolute():
        live_cfg_file = repo_root / live_cfg_file
    if not term_cfg_file.is_absolute():
        term_cfg_file = repo_root / term_cfg_file
    return _run_preflight(repo_root, data_dir, live_cfg_file, term_cfg_file)


def _run_preflight(
    repo_root: Path,
    data_dir: Path,
    live_cfg_file: Path,
    term_cfg_file: Path,
) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    blockers: list[str] = []

    # 1. Node runtime
    node_bin = os.environ.get("NODE_BIN") or shutil.which("node")
    node_ver = None
    node_ok = False
    if node_bin:
        try:
            proc = subprocess.run([node_bin, "--version"], capture_output=True, text=True, timeout=5)
            node_ver = proc.stdout.strip()
            major = int(node_ver.lstrip("v").split(".")[0])
            node_ok = major >= 20
        except Exception:
            node_ok = False
    checks.append({"id": "node_runtime", "ok": node_ok, "version": node_ver})
    if not node_ok:
        blockers.append("NODE_22_REQUIRED")

    # 2. SDK & Anchor dependencies in research/live/node_modules
    live_nm = repo_root / "research" / "live" / "node_modules"
    req_pkgs = ("@meteora-ag/dlmm", "@solana/web3.js", "@solana/spl-token", "@coral-xyz/anchor")
    missing_pkgs = [pkg for pkg in req_pkgs if not (live_nm / pkg).exists() and not (repo_root / "node_modules" / pkg).exists()]
    checks.append({"id": "live_node_modules", "ok": len(missing_pkgs) == 0, "missing": missing_pkgs})
    if missing_pkgs:
        blockers.append("LIVE_SDK_DEPENDENCIES_MISSING")

    # 3. Pinned DLMM IDL
    idl_file = data_dir / "raw" / "dlmm-idl.json"
    idl_ok = idl_file.is_file() and _idl_git_blob_sha1(idl_file) == IDL_BLOB
    checks.append({"id": "pinned_idl", "ok": idl_ok, "path": str(idl_file.relative_to(repo_root)) if idl_file.exists() else "data/raw/dlmm-idl.json"})
    if not idl_ok:
        blockers.append("PINNED_DLMM_IDL_MISSING_OR_MISMATCH")

    # 4. Live & Terminal configs
    for cid, cpath in (("live_config", live_cfg_file), ("terminal_config", term_cfg_file)):
        if cpath.is_file():
            try:
                payload = json.loads(cpath.read_text(encoding="utf-8"))
                pool = payload.get("pool")
                valid_pool = isinstance(pool, str) and POOL_RE.fullmatch(pool) is not None
                checks.append(
                    {
                        "id": cid,
                        "ok": valid_pool,
                        "path": str(cpath),
                        "pool": pool,
                        "researchPoolsCount": len(payload.get("researchPools") or []),
                    }
                )
                if not valid_pool:
                    blockers.append(f"{cid.upper()}_INVALID_POOL")
            except Exception:
                checks.append({"id": cid, "ok": False, "path": str(cpath)})
                blockers.append(f"{cid.upper()}_MALFORMED_JSON")
        else:
            checks.append({"id": cid, "ok": False, "path": str(cpath)})
            blockers.append(f"{cid.upper()}_MISSING")

    # 5. Redacted RPC check
    rpc_info = _redact_url(os.environ.get("SOLANA_RPC_URL"))
    checks.append({"id": "solana_rpc_env", "ok": rpc_info["configured"], **rpc_info})
    if not rpc_info["configured"]:
        blockers.append("SOLANA_RPC_URL_NOT_SET")

    # 6. Existing local raw captures inventory
    raw_dir = data_dir / "raw"
    acc_dirs = sorted(raw_dir.glob("accounts-*")) if raw_dir.is_dir() else []
    sw_dirs = sorted(raw_dir.glob("swaps-*")) if raw_dir.is_dir() else []
    live_pools = [p.name for p in sorted((data_dir / "live").iterdir()) if p.is_dir()] if (data_dir / "live").is_dir() else []

    return {
        "readyForStartSh": len(blockers) == 0,
        "blockers": blockers,
        "checks": checks,
        "localArchive": {
            "rawAccountCaptures": len(acc_dirs),
            "rawSwapCaptures": len(sw_dirs),
            "liveStatePools": live_pools,
        },
    }


def _iter_decoded_raw_captures_via_node(
    repo_root: Path,
    idl_path: Path,
    account_dirs: list[Path],
    swap_dirs: list[Path],
) -> Iterator[dict[str, Any]]:
    """Stream-decode raw T01/T04 captures in a single Node process without ARG_MAX or V8 string-limit bottlenecks."""
    if not account_dirs and not swap_dirs:
        return
    node_bin = os.environ.get("NODE_BIN") or shutil.which("node")
    if not node_bin or not idl_path.is_file():
        yield {"kind": "error", "reason": "NODE_OR_IDL_UNAVAILABLE"}
        return

    with tempfile.TemporaryDirectory(prefix="dlmm_live_bridge_") as tmp_dir:
        in_path = Path(tmp_dir) / "input.json"
        out_path = Path(tmp_dir) / "output.jsonl"
        in_path.write_text(
            json.dumps(
                {
                    "idl": str(idl_path),
                    "outPath": str(out_path),
                    "accountDirs": [str(p) for p in account_dirs],
                    "swapDirs": [str(p) for p in swap_dirs],
                }
            ),
            encoding="utf-8",
        )

        script = """
import {createWriteStream, readFileSync} from 'node:fs';
import {readFile} from 'node:fs/promises';
import {join} from 'node:path';
import {createHash} from 'node:crypto';
import {createRequire} from 'node:module';
import {readCapture, decodePool, PROGRAM, SDK_COMMIT, IDL_BLOB, blob} from './research/live/inspect-pool.mjs';
import {decodeBins} from './research/live/inspect-bins.mjs';
import {resolveReadMessage} from './research/live/transaction-version.mjs';
import {verifyIndexPages} from './research/live/history-index-evidence.mjs';
import {collapseSingleSwapTwin} from './research/live/paper-event-core.mjs';

const req = createRequire(new URL('./research/live/inspect-swaps.mjs', import.meta.url));
const anchor = req('@coral-xyz/anchor');
const bs58Mod = req('bs58');
const bs58 = typeof bs58Mod.decode === 'function' ? bs58Mod : bs58Mod.default;
const {PublicKey} = req('@solana/web3.js');

const payload = JSON.parse(readFileSync(process.argv[1], 'utf8'));
const idlBytes = await readFile(payload.idl);
if (blob(idlBytes) !== IDL_BLOB) throw new Error('pinned IDL mismatch');
const idl = JSON.parse(idlBytes);
const coder = new anchor.BorshCoder(idl);
const parser = new anchor.EventParser(PROGRAM, coder);
const swapDiscriminators = idl.instructions.filter(x => /^swap/i.test(x.name)).map(x => Buffer.from(x.discriminator));
const TAG = Buffer.from('e445a52e51cb9a1d', 'hex');

const sha = b => createHash('sha256').update(b).digest('hex');
const key = v => new PublicKey(v).toBase58();
const assert = (v, m) => { if (!v) throw new Error(m); };
const u = (v, bits = 64) => { const n = BigInt(v.toString()); assert(n >= 0n && n < (1n << BigInt(bits)), 'invalid unsigned field'); return n.toString(); };
const i32 = v => { assert(Number.isInteger(v) && v >= -2147483648 && v <= 2147483647, 'invalid bin id'); return v; };

function normalize(e, pool) {
  const d = e.data;
  if (!['Swap', 'Swap2Evt'].includes(e.name) || key(d.lb_pair) !== pool) return null;
  assert(typeof d.swap_for_y === 'boolean', 'direction absent');
  const row = {
    event: e.name, pool, from: key(d.from), startBinId: i32(d.start_bin_id), endBinId: i32(d.end_bin_id),
    swapForY: d.swap_for_y, direction: d.swap_for_y ? 'X_TO_Y' : 'Y_TO_X',
    amountInRaw: u(d.amount_in), amountOutRaw: u(d.amount_out), feeBpsFieldRaw: u(d.fee_bps, 128),
    protocolFeeRaw: u(d.protocol_fee), hostFeeRaw: u(d.host_fee), perBinStatus: 'UNAVAILABLE',
  };
  if (e.name === 'Swap2Evt') {
    assert(typeof d.fees_on_input === 'boolean' && typeof d.fees_on_token_x === 'boolean', 'fee flags absent');
    Object.assign(row, {amountLeftRaw: u(d.amount_left), mmFeeRaw: u(d.mm_fee), limitOrderFeeRaw: u(d.limit_order_fee), feeOnInput: d.fees_on_input, feeToken: d.fees_on_token_x ? 'X' : 'Y'});
  } else {
    Object.assign(row, {legacyFeeRaw: u(d.fee), mmFeeRaw: null, feeToken: null});
  }
  return row;
}

const out = createWriteStream(payload.outPath, {encoding: 'utf8'});
const writeLine = obj => new Promise((res, rej) => {
  if (out.write(JSON.stringify(obj) + '\\n')) res();
  else out.once('drain', res);
});

for (const dir of payload.accountDirs) {
  try {
    const {m, accounts} = await readCapture(dir);
    const raw = accounts.get(m.pool);
    assert(raw && !raw.executable && raw.owner.equals(PROGRAM), 'Pool account owner mismatch or missing');
    const ctx = {m, accounts, coder: coder.accounts, pair: coder.accounts.decode('LbPair', raw.data)};
    const identity = decodePool(ctx);
    const bins = decodeBins(ctx);
    const p = ctx.pair;
    let feeState = null;
    if (p?.parameters && p?.v_parameters) {
      feeState = {
        static: {
          base_factor: String(p.parameters.base_factor ?? 0),
          base_fee_power_factor: String(p.parameters.base_fee_power_factor ?? 0),
          variable_fee_control: String(p.parameters.variable_fee_control ?? 0),
          protocol_share: String(p.parameters.protocol_share ?? 0),
        },
        variable: {
          volatility_accumulator: String(p.v_parameters.volatility_accumulator ?? 0),
        },
      };
    }
    await writeLine({kind: 'market', dir, manifest: ctx.m, identity, bins, feeState});
  } catch (e) {
    await writeLine({kind: 'error', dir, reason: String(e?.message || e)});
  }
}

const txDecodeCache = new Map();
const blockSigCache = new Map();

for (const dir of payload.swapDirs) {
  try {
    const m = JSON.parse(await readFile(join(dir, 'manifest.json'), 'utf8'));
    assert(m.schemaVersion === 1 && m.commitment === 'finalized' && key(m.pool) === m.pool && Array.isArray(m.files) && Array.isArray(m.signatures), 'invalid capture manifest');
    const position = m.position ? key(m.position) : null;
    if (position) continue;
    const files = new Map();
    for (const f of m.files) {
      assert(typeof f.file === 'string' && /^(signatures-\\d+|block-\\d+|tx-[1-9A-HJ-NP-Za-km-z]{64,88})\\.json$/.test(f.file) && !files.has(f.file), 'invalid or duplicate evidence path');
      files.set(f.file, f);
    }
    async function load(file, method, param) {
      const f = files.get(file);
      assert(f && f.method === method && f.params?.[0] === param && f.params?.[1]?.commitment === 'finalized', 'missing/mismatched finalized request evidence');
      const b = await readFile(join(dir, file));
      assert(sha(b) === f.sha256, 'evidence hash mismatch');
      const p = JSON.parse(b);
      assert(p.jsonrpc === '2.0' && p.id === f.requestId && !p.error && p.result != null, 'invalid evidence payload');
      return p.result;
    }
    const gaps = [...(m.gaps ?? [])];
    try {
      const pages = [];
      for (const file of [...files.keys()].filter(k => k.startsWith('signatures-')).sort((a, b) => Number(a.slice(11, -5)) - Number(b.slice(11, -5)))) {
        const request = files.get(file), rows = await load(file, 'getSignaturesForAddress', m.indexAddress);
        pages.push({file, request, rows});
      }
      verifyIndexPages(m, pages);
    } catch {
      gaps.push({reason: 'HISTORY_INDEX_EVIDENCE_INVALID'});
    }
    const seen = new Set(), transactions = [], events = [];
    for (const s of m.signatures) {
      try {
        assert(typeof s.signature === 'string' && /^[1-9A-HJ-NP-Za-km-z]{64,88}$/.test(s.signature) && Number.isSafeInteger(s.slot) && s.slot >= 0 && !seen.has(s.signature), 'invalid or duplicate signature');
        seen.add(s.signature);
        const txFileMeta = files.get('tx-' + s.signature + '.json');
        const blkFileMeta = files.get('block-' + s.slot + '.json');
        const cacheKey = `${m.pool}:${s.signature}:${txFileMeta?.sha256 || ''}:${blkFileMeta?.sha256 || ''}`;
        let cached = txDecodeCache.get(cacheKey);
        if (!cached) {
          const tx = await load('tx-' + s.signature + '.json', 'getTransaction', s.signature);
          assert(tx.slot === s.slot && tx.transaction.signatures[0] === s.signature && tx.meta && 'err' in s && 'err' in tx.meta && JSON.stringify(s.err) === JSON.stringify(tx.meta.err) && s.blockTime === tx.blockTime, 'transaction identity or outcome mismatch');
          const blkKey = `${s.slot}:${blkFileMeta?.sha256 || ''}`;
          let blkSigs = blockSigCache.get(blkKey);
          if (!blkSigs) {
            const b = await load('block-' + s.slot + '.json', 'getBlock', s.slot);
            assert(Array.isArray(b.signatures) && new Set(b.signatures).size === b.signatures.length, 'invalid block signature order');
            blkSigs = b.signatures;
            if (blockSigCache.size > 4000) blockSigCache.clear();
            blockSigCache.set(blkKey, blkSigs);
          }
          const txIndex = blkSigs.indexOf(s.signature);
          assert(txIndex >= 0, 'transaction missing in block');
          const {meta, msg, keys, version} = resolveReadMessage(tx);
          const record = {signature: s.signature, slot: s.slot, txIndex, blockTime: tx.blockTime, transactionVersion: version, success: meta.err === null, networkFeeLamports: Number.isSafeInteger(meta.fee) ? String(meta.fee) : null, eventCount: 0};
          const txGaps = [], txEvents = [];
          if (record.success) {
            const cpi = [], logs = [];
            for (const group of meta.innerInstructions ?? []) {
              for (const [innerIndex, ix] of group.instructions.entries()) {
                if (keys[ix.programIdIndex] !== PROGRAM.toBase58() || typeof ix.data !== 'string') continue;
                const raw = Buffer.from(bs58.decode(ix.data));
                if (raw.length < 8 || !raw.subarray(0, 8).equals(TAG)) continue;
                const e = coder.events.decode(raw.subarray(8).toString('base64'));
                if (!e) { txGaps.push({signature: s.signature, reason: 'UNKNOWN_CPI_EVENT'}); continue; }
                const row = normalize(e, m.pool);
                if (row) cpi.push({...row, outerIndex: group.index, innerIndex, source: 'CPI'});
              }
            }
            if (Array.isArray(meta.logMessages)) {
              for (const e of parser.parseLogs(meta.logMessages)) {
                const row = normalize(e, m.pool);
                if (row) logs.push({...row, outerIndex: null, innerIndex: null, source: 'LOG'});
              }
            } else txGaps.push({signature: s.signature, reason: 'LOGS_UNAVAILABLE'});
            const fingerprint = r => JSON.stringify(Object.fromEntries(Object.entries(r).filter(([k]) => !['outerIndex', 'innerIndex', 'source'].includes(k))));
            if (cpi.length && logs.length && JSON.stringify(cpi.map(fingerprint)) !== JSON.stringify(logs.map(fingerprint))) txGaps.push({signature: s.signature, reason: 'CPI_LOG_EVENT_MISMATCH'});
            const rawRows = cpi.length ? cpi : logs;
            if (!cpi.length && logs.length) txGaps.push({signature: s.signature, reason: 'LOG_ONLY_NO_INSTRUCTION_PATH'});
            let calls = 0;
            for (const ix of [...(msg.instructions ?? []), ...(meta.innerInstructions ?? []).flatMap(g => g.instructions)]) {
              if (keys[ix.programIdIndex] !== PROGRAM.toBase58() || keys[ix.accounts?.[0]] !== m.pool || typeof ix.data !== 'string') continue;
              const d = Buffer.from(bs58.decode(ix.data));
              if (swapDiscriminators.some(tag => d.subarray(0, tag.length).equals(tag))) calls++;
            }
            const rows = collapseSingleSwapTwin(rawRows, calls);
            if (calls !== rows.length) txGaps.push({signature: s.signature, reason: 'SWAP_CALL_EVENT_COUNT_MISMATCH', calls, events: rows.length});
            if (meta.innerInstructions == null) txGaps.push({signature: s.signature, reason: 'INNER_INSTRUCTIONS_UNAVAILABLE'});
            for (const [eventIndex, row] of rows.entries()) {
              txEvents.push({...row, signature: s.signature, slot: s.slot, txIndex, eventIndex, blockTime: tx.blockTime, id: s.signature + ':' + row.source + ':' + (row.outerIndex ?? 'unknown') + ':' + (row.innerIndex ?? eventIndex)});
            }
            record.eventCount = rows.length;
            record.swapCalls = calls;
          }
          cached = {record, txGaps, txEvents};
          if (txDecodeCache.size > 50000) txDecodeCache.clear();
          txDecodeCache.set(cacheKey, cached);
        }
        transactions.push(cached.record);
        for (const g of cached.txGaps) gaps.push(g);
        for (const ev of cached.txEvents) events.push(ev);
      } catch (e) {
        gaps.push({signature: s.signature, reason: 'TRANSACTION_INSPECTION_FAILED', detail: String(e?.message || e).slice(0, 180)});
      }
    }
    await writeLine({kind: 'swap', dir, decoded: {pool: m.pool, idlBlob: IDL_BLOB, position: null, gaps, transactions, events}});
  } catch (e) {
    await writeLine({kind: 'error', dir, reason: String(e?.message || e)});
  }
}

await new Promise(res => out.end(res));
"""
        proc = subprocess.run(
            [node_bin, "--input-type=module", "-e", script, str(in_path)],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            yield {"kind": "error", "reason": proc.stderr.strip() or f"NODE_EXIT_{proc.returncode}"}
            return
        if out_path.is_file():
            with out_path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    s = line.strip()
                    if s:
                        yield json.loads(s)


def _extract_snapshot_bundle(
    identity: dict[str, Any],
    bins_report: dict[str, Any],
    observed_ms: int,
    source_sha: str,
    fee_state: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    pool = identity.get("pool")
    if (
        not isinstance(pool, str)
        or POOL_RE.fullmatch(pool) is None
        or bins_report.get("status") != "BITMAP_COVERAGE_CHECKED_UNVERIFIED"
        or identity.get("slot") != bins_report.get("slot")
    ):
        return None
    sides = identity.get("sides") or []
    if len(sides) == 2 and "decimals" in sides[0] and "decimals" in sides[1]:
        dx = int(sides[0]["decimals"])
        dy = int(sides[1]["decimals"])
    elif "decimalsX" in identity and "decimalsY" in identity:
        dx = int(identity["decimalsX"])
        dy = int(identity["decimalsY"])
    else:
        return None

    slot = int(identity["slot"])
    mint_x = str(identity["mintX"])
    mint_y = str(identity["mintY"])
    active_id = int(identity["activeId"])
    bin_step = int(identity["binStep"])
    cov = bins_report.get("coverage") or {}
    arrays = bins_report.get("arrays") or []
    expected_arrays = int(cov.get("expected", len(arrays)))
    decoded_arrays = int(cov.get("decoded", len(arrays)))
    if expected_arrays != decoded_arrays or cov.get("missing", 0) != 0 or cov.get("unsupported", 0) != 0:
        return None

    src_hash = source_sha if (isinstance(source_sha, str) and HEX64_RE.fullmatch(source_sha)) else hashlib.sha256(
        f"{pool}:{slot}:{observed_ms}".encode("utf-8")
    ).hexdigest()
    decoded_hash = hashlib.sha256(
        json.dumps({"pool": pool, "slot": slot, "activeId": active_id, "arrays": len(arrays)}, sort_keys=True).encode("utf-8")
    ).hexdigest()
    day_str = _ms_to_utc_day(observed_ms)

    pool_row = {
        "pool": pool,
        "day": day_str,
        "source_sha256": src_hash,
        "idlBlob": str(identity.get("idlBlob") or IDL_BLOB),
        "mintX": mint_x,
        "mintY": mint_y,
        "feeStateJson": json.dumps(fee_state, separators=(",", ":")) if fee_state else None,
        "decoded_sha256": decoded_hash,
        "slot": slot,
        "observedAtMs": int(observed_ms),
        "decimalsX": dx,
        "decimalsY": dy,
        "activeId": active_id,
        "binStep": bin_step,
        "expectedArrays": expected_arrays,
        "decodedArrays": decoded_arrays,
    }

    bin_rows: list[dict[str, Any]] = []
    for arr in arrays:
        arr_addr = str(arr.get("address") or ("Arr" + "1" * 41))
        arr_idx = int(arr.get("index", 0))
        arr_ver = int(arr.get("version", 2))
        for b in arr.get("bins") or []:
            bin_rows.append(
                {
                    "pool": pool,
                    "day": day_str,
                    "source_sha256": src_hash,
                    "idlBlob": str(identity.get("idlBlob") or IDL_BLOB),
                    "mintX": mint_x,
                    "mintY": mint_y,
                    "arrayAddress": arr_addr,
                    "amountXRaw": str(b.get("amountXRaw", "0")),
                    "amountYRaw": str(b.get("amountYRaw", "0")),
                    "priceQ64Raw": str(b["priceQ64Raw"]),
                    "liquiditySupplyRaw": str(b.get("liquiditySupplyRaw", "0")),
                    "feeXPerTokenRaw": str(b.get("feeXPerTokenRaw", "0")),
                    "feeYPerTokenRaw": str(b.get("feeYPerTokenRaw", "0")),
                    "openOrderAmountRaw": None if b.get("openOrderAmountRaw") is None else str(b["openOrderAmountRaw"]),
                    "totalProcessingOrderAmountRaw": None
                    if b.get("totalProcessingOrderAmountRaw") is None
                    else str(b["totalProcessingOrderAmountRaw"]),
                    "processedOrderRemainingAmountRaw": None
                    if b.get("processedOrderRemainingAmountRaw") is None
                    else str(b["processedOrderRemainingAmountRaw"]),
                    "slot": slot,
                    "observedAtMs": int(observed_ms),
                    "decimalsX": dx,
                    "decimalsY": dy,
                    "activeId": active_id,
                    "binStep": bin_step,
                    "arrayIndex": arr_idx,
                    "arrayVersion": arr_ver,
                    "binId": int(b["binId"]),
                }
            )
    if not bin_rows:
        return None
    return {"pool": pool, "day": day_str, "slot": slot, "observedAtMs": int(observed_ms), "pool_row": pool_row, "bin_rows": bin_rows}


def _extract_decoded_swaps(
    decoded: dict[str, Any],
    pool_filter: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    pool = decoded.get("pool")
    if not isinstance(pool, str) or POOL_RE.fullmatch(pool) is None:
        return [], []
    if pool_filter and pool != pool_filter:
        return [], []
    if decoded.get("position") is not None or decoded.get("gaps"):
        return [], []

    tx_rows: list[dict[str, Any]] = []
    swap_rows: list[dict[str, Any]] = []
    tx_map: dict[str, dict[str, Any]] = {}
    for tx in decoded.get("transactions") or []:
        sig = tx.get("signature")
        bt = tx.get("blockTime")
        slot = tx.get("slot")
        if not isinstance(sig, str) or bt is None or slot is None:
            continue
        day_str = _ms_to_utc_day(int(bt) * 1000)
        tx_sha = hashlib.sha256(sig.encode("utf-8")).hexdigest()
        tx_idx = int(tx.get("txIndex", 0))
        ok = tx.get("success") is True
        tx_rec = {
            "pool": pool,
            "day": day_str,
            "source_sha256": tx_sha,
            "signature": sig,
            "decodeStatus": "DECODED_UNVERIFIED" if ok else "FAILED_TRANSACTION",
            "gapsJson": "[]",
            "slot": int(slot),
            "blockTime": int(bt),
            "txIndex": tx_idx,
            "swapCount": int(tx.get("eventCount", 0)),
            "liquidityCount": 0,
        }
        tx_rows.append(tx_rec)
        if ok:
            tx_map[sig] = tx_rec

    for ev in decoded.get("events") or []:
        sig = ev.get("signature")
        tx_rec = tx_map.get(sig) if isinstance(sig, str) else None
        if tx_rec is None:
            continue
        direction = ev.get("direction")
        if direction not in ("X_TO_Y", "Y_TO_X"):
            continue
        swap_rows.append(
            {
                "pool": pool,
                "day": tx_rec["day"],
                "source_sha256": tx_rec["source_sha256"],
                "id": str(ev.get("id") or f"{sig}:{ev.get('eventIndex', 0)}"),
                "signature": sig,
                "event": str(ev.get("event") or "Swap2Evt"),
                "direction": direction,
                "source": str(ev.get("source") or "CPI"),
                "idlBlob": str(decoded.get("idlBlob") or IDL_BLOB),
                "feeToken": ev.get("feeToken"),
                "orderSource": "BLOCK_SIGNATURES",
                "decodeStatus": "DECODED_UNVERIFIED",
                "amountInRaw": str(ev["amountInRaw"]),
                "amountOutRaw": str(ev["amountOutRaw"]),
                "feeBpsFieldRaw": str(ev.get("feeBpsFieldRaw") or "0"),
                "protocolFeeRaw": str(ev.get("protocolFeeRaw") or "0"),
                "hostFeeRaw": str(ev.get("hostFeeRaw") or "0"),
                "legacyFeeRaw": None if ev.get("legacyFeeRaw") is None else str(ev["legacyFeeRaw"]),
                "mmFeeRaw": None if ev.get("mmFeeRaw") is None else str(ev["mmFeeRaw"]),
                "amountLeftRaw": None if ev.get("amountLeftRaw") is None else str(ev["amountLeftRaw"]),
                "limitOrderFeeRaw": None if ev.get("limitOrderFeeRaw") is None else str(ev["limitOrderFeeRaw"]),
                "slot": int(ev["slot"]),
                "txIndex": int(ev.get("txIndex", tx_rec["txIndex"])),
                "eventIndex": int(ev.get("eventIndex", 0)),
                "blockTime": int(ev["blockTime"]),
                "outerIndex": int(ev["outerIndex"]) if ev.get("outerIndex") is not None else 0,
                "innerIndex": int(ev["innerIndex"]) if ev.get("innerIndex") is not None else 0,
                "startBinId": int(ev.get("startBinId", 0)),
                "endBinId": int(ev.get("endBinId", 0)),
                "feeOnInput": bool(ev.get("feeOnInput", True)),
            }
        )
    return tx_rows, swap_rows


def export_live_to_warehouse(
    repo_root: Path,
    output_dir: Path,
    data_dir: Path | None = None,
    pool_filter: str | None = None,
    study_name: str | None = None,
    idl_path: Path | None = None,
) -> dict[str, Any]:
    """Export local data/live & data/raw captures into an A100-verified Parquet study directory."""
    repo_root = Path(repo_root).resolve()
    d_root = Path(data_dir).resolve() if data_dir else (repo_root / "data")
    idl_file = Path(idl_path).resolve() if idl_path else (d_root / "raw" / "dlmm-idl.json")
    out_root = Path(output_dir).expanduser().resolve()

    snapshots_by_pool_slot: dict[tuple[str, int], dict[str, Any]] = {}
    txs_by_pool_sig: dict[tuple[str, str], dict[str, Any]] = {}
    swaps_by_pool_id: dict[tuple[str, str], dict[str, Any]] = {}
    decode_warnings: list[Any] = []

    def _add_bundle(b: dict[str, Any] | None) -> None:
        if b is None:
            return
        if pool_filter and b["pool"] != pool_filter:
            return
        key = (b["pool"], b["slot"])
        prev = snapshots_by_pool_slot.get(key)
        if prev is None or b["observedAtMs"] >= prev["observedAtMs"]:
            snapshots_by_pool_slot[key] = b

    # 1. Collect pre-decoded streams from data/live/<pool>/state.json
    live_root = d_root / "live"
    if live_root.is_dir():
        for pdir in sorted(live_root.iterdir()):
            st_file = pdir / "state.json"
            if not st_file.is_file():
                continue
            try:
                st = json.loads(st_file.read_text(encoding="utf-8"))
            except Exception as exc:
                decode_warnings.append({"file": str(st_file), "reason": str(exc)})
                continue
            p_addr = st.get("pool")
            if pool_filter and p_addr != pool_filter:
                continue
            streams = st.get("streams") or {}
            mkt_s = streams.get("market") or {}
            for ev_obj, rec_ms in (
                (mkt_s.get("evidence"), mkt_s.get("receivedAt")),
                (mkt_s.get("previousEvidence"), mkt_s.get("previousReceivedAt")),
            ):
                if isinstance(ev_obj, dict) and isinstance(rec_ms, int):
                    ident = ev_obj.get("identity") or {}
                    bins_r = ev_obj.get("bins") or {}
                    _add_bundle(
                        _extract_snapshot_bundle(
                            ident,
                            bins_r,
                            rec_ms,
                            str(ident.get("rawHash") or ""),
                            ev_obj.get("feeState"),
                        )
                    )
            hist_s = streams.get(f"history:{p_addr}") or {}
            for ev_obj in (hist_s.get("evidence"), hist_s.get("previousEvidence")):
                if isinstance(ev_obj, dict):
                    dec = ev_obj.get("decoded") or (ev_obj.get("recentHead") or {}).get("evidence", {}).get("decoded")
                    if isinstance(dec, dict):
                        t_rows, s_rows = _extract_decoded_swaps(dec, pool_filter=pool_filter)
                        for tr in t_rows:
                            txs_by_pool_sig[(tr["pool"], tr["signature"])] = tr
                        for sr in s_rows:
                            swaps_by_pool_id[(sr["pool"], sr["id"])] = sr

    # 2. Scan data/raw/accounts-* and data/raw/swaps-*
    raw_root = d_root / "raw"
    pending_account_dirs: list[Path] = []
    pending_swap_dirs: list[Path] = []
    if raw_root.is_dir():
        for cdir in sorted(raw_root.iterdir()):
            if not cdir.is_dir():
                continue
            m_file = cdir / "manifest.json"
            if not m_file.is_file():
                continue
            try:
                m = json.loads(m_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            c_pool = m.get("pool")
            if pool_filter and c_pool != pool_filter:
                continue

            if cdir.name.startswith("accounts-") and m.get("status") in ("CAPTURED_UNVERIFIED", "PARTIAL"):
                sidecar = cdir / "decoded.json"
                obs_ms = _iso_to_ms(m.get("receivedAt") or m.get("requestedAt"))
                raw_sha = (m.get("raw") or {}).get("sha256", "")
                if sidecar.is_file() and obs_ms is not None:
                    try:
                        sc = json.loads(sidecar.read_text(encoding="utf-8"))
                        _add_bundle(
                            _extract_snapshot_bundle(
                                sc["identity"],
                                sc["bins"],
                                obs_ms,
                                raw_sha,
                                sc.get("feeState"),
                            )
                        )
                        continue
                    except Exception as exc:
                        decode_warnings.append({"dir": str(cdir), "reason": str(exc)})
                slot = m.get("contextSlot")
                if isinstance(c_pool, str) and isinstance(slot, int) and (c_pool, slot) in snapshots_by_pool_slot:
                    continue
                pending_account_dirs.append(cdir)
            elif cdir.name.startswith("swaps-") and m.get("status") == "BOUNDED_SAMPLE_CAPTURED_UNVERIFIED" and m.get("position") is None:
                sidecar = cdir / "decoded.json"
                if sidecar.is_file():
                    try:
                        sc = json.loads(sidecar.read_text(encoding="utf-8"))
                        t_rows, s_rows = _extract_decoded_swaps(sc, pool_filter=pool_filter)
                        for tr in t_rows:
                            txs_by_pool_sig[(tr["pool"], tr["signature"])] = tr
                        for sr in s_rows:
                            swaps_by_pool_id[(sr["pool"], sr["id"])] = sr
                        continue
                    except Exception as exc:
                        decode_warnings.append({"dir": str(cdir), "reason": str(exc)})
                pending_swap_dirs.append(cdir)

    if pending_account_dirs or pending_swap_dirs:
        for item in _iter_decoded_raw_captures_via_node(repo_root, idl_file, pending_account_dirs, pending_swap_dirs):
            kind = item.get("kind")
            if kind == "error":
                decode_warnings.append(item)
            elif kind == "market":
                m = item["manifest"]
                obs_ms = _iso_to_ms(m.get("receivedAt") or m.get("requestedAt"))
                if obs_ms is None:
                    continue
                _add_bundle(
                    _extract_snapshot_bundle(
                        item["identity"],
                        item["bins"],
                        obs_ms,
                        str((m.get("raw") or {}).get("sha256") or ""),
                        item.get("feeState"),
                    )
                )
            elif kind == "swap":
                t_rows, s_rows = _extract_decoded_swaps(item["decoded"], pool_filter=pool_filter)
                for tr in t_rows:
                    txs_by_pool_sig[(tr["pool"], tr["signature"])] = tr
                for sr in s_rows:
                    swaps_by_pool_id[(sr["pool"], sr["id"])] = sr

    if not snapshots_by_pool_slot:
        raise ValueError("NO_ELIGIBLE_LIVE_SNAPSHOTS_FOUND")

    # 3. Group by (pool, day) and write Zstd Parquet partitions
    study_id = study_name or (out_root.name if out_root.name.startswith("study-") else "study-live-export-0001")
    study_dir = out_root if out_root.name == study_id else (out_root / study_id)
    study_dir.mkdir(parents=True, exist_ok=True)

    # Preserve non-overlapping (pool, day) revisions if catalog.json already exists
    existing_revisions: dict[tuple[str, str], dict[str, Any]] = {}
    existing_pools_anchor: dict[str, int] = {}
    started_ms_candidates: list[int] = []
    cat_path = study_dir / "catalog.json"
    if cat_path.is_file():
        try:
            old_cat = json.loads(cat_path.read_text(encoding="utf-8"))
            if isinstance(old_cat.get("startedMs"), int):
                started_ms_candidates.append(int(old_cat["startedMs"]))
            for p_entry in old_cat.get("pools") or []:
                if isinstance(p_entry.get("pool"), str) and isinstance(p_entry.get("anchorExclusive"), int):
                    existing_pools_anchor[p_entry["pool"]] = int(p_entry["anchorExclusive"])
            for rev in old_cat.get("revisions") or []:
                existing_revisions[(rev["pool"], rev["day"])] = rev
        except Exception:
            pass

    partitions: dict[tuple[str, str], dict[str, list[dict[str, Any]]]] = {}
    for b in sorted(snapshots_by_pool_slot.values(), key=lambda x: (x["pool"], x["slot"])):
        key = (b["pool"], b["day"])
        part = partitions.setdefault(
            key,
            {"bin_snapshots": [], "pool_snapshots": [], "swaps": [], "liquidity_events": [], "transactions": [], "indexed": []},
        )
        part["pool_snapshots"].append(b["pool_row"])
        part["bin_snapshots"].extend(b["bin_rows"])
        started_ms_candidates.append(b["observedAtMs"])
        cur_anchor = existing_pools_anchor.get(b["pool"])
        cand_anchor = max(0, b["slot"] - 1)
        existing_pools_anchor[b["pool"]] = cand_anchor if cur_anchor is None else min(cur_anchor, cand_anchor)

    # Attach swaps & transactions to matching pool/day partitions (only for pools with snapshots)
    exported_pools = {p for (p, _) in partitions}
    for tr in sorted(txs_by_pool_sig.values(), key=lambda x: (x["pool"], x["slot"], x["txIndex"])):
        if tr["pool"] not in exported_pools:
            continue
        key = (tr["pool"], tr["day"])
        if key in partitions:
            partitions[key]["transactions"].append(tr)
    for sr in sorted(swaps_by_pool_id.values(), key=lambda x: (sr["pool"], x["slot"], x["txIndex"], x["eventIndex"])):
        if sr["pool"] not in exported_pools:
            continue
        key = (sr["pool"], sr["day"])
        if key in partitions:
            partitions[key]["swaps"].append(sr)

    written_revisions: list[dict[str, Any]] = []
    for (pool, day_str), tables_data in sorted(partitions.items()):
        tmp_dir = study_dir / pool / day_str / "_staging_export"
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir)
        tmp_dir.mkdir(parents=True, exist_ok=True)

        files_meta: list[dict[str, Any]] = []
        fp_hasher = hashlib.sha256(f"{pool}:{day_str}:v3".encode("utf-8"))
        for kind, schema in SCHEMAS.items():
            pq_path = tmp_dir / f"{kind}.parquet"
            tbl = pa.Table.from_pylist(tables_data[kind], schema=schema)
            pq.write_table(tbl, pq_path, compression="zstd")
            f_sha = sha256_file(pq_path)
            fp_hasher.update(f"{kind}:{f_sha}".encode("utf-8"))
            files_meta.append(
                {
                    "path": pq_path.name,
                    "kind": kind,
                    "rows": tbl.num_rows,
                    "bytes": pq_path.stat().st_size,
                    "sha256": f_sha,
                }
            )

        fp = fp_hasher.hexdigest()
        rev_name = f"revision-{fp}"
        rev_dir = study_dir / pool / day_str / rev_name
        if rev_dir.exists():
            shutil.rmtree(rev_dir)
        tmp_dir.rename(rev_dir)

        lo_ms, hi_ms = _day_bounds_ms(day_str)
        slots = [int(r["slot"]) for r in tables_data["pool_snapshots"]]
        min_slot = min(slots)
        max_slot = max(slots)
        decoded_tx_n = sum(1 for r in tables_data["transactions"] if r["decodeStatus"] == "DECODED_UNVERIFIED")
        manifest = {
            "schemaVersion": 1,
            "kind": "FORWARD_DAILY_OBSERVATIONS",
            "pool": pool,
            "day": day_str,
            "createdAt": dt.datetime.now(dt.timezone.utc).isoformat(),
            "fingerprint": fp,
            "fingerprintVersion": 3,
            "fromMs": lo_ms,
            "untilMs": hi_ms,
            "partialUtcDay": True,
            "sourceState": {
                "anchor": max(0, min_slot - 1),
                "watermark": max_slot,
                "snapshots": {"n": len(tables_data["pool_snapshots"]), "maxSlot": max_slot},
                "indexed": {"n": 0},
                "transactions": {"n": len(tables_data["transactions"]), "decoded": decoded_tx_n},
                "nullBlockTime": 0,
            },
            "quality": {"tx_DECODED_UNVERIFIED": decoded_tx_n},
            "files": files_meta,
            "snapshotClock": "LOCAL_RECEIPT_UTC",
            "transactionClock": "CHAIN_BLOCK_TIME_UTC",
            "historyComplete": False,
            "exactReplayReady": False,
            "statisticalSufficiency": "NOT_ASSESSED",
            "rawEvidenceRetainedInSQLite": False,
        }
        m_path = rev_dir / "manifest.json"
        m_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        verify_revision(study_dir, pool, day_str, rev_name, verify_hashes=True)

        rev_entry = {
            "pool": pool,
            "day": day_str,
            "revision": rev_name,
            "manifest": f"{pool}/{day_str}/{rev_name}/manifest.json",
            "manifestSha256": sha256_file(m_path),
            "sourceState": manifest["sourceState"],
            "quality": manifest["quality"],
            "files": files_meta,
            "rowsByTable": {k: len(v) for k, v in tables_data.items()},
        }
        existing_revisions[(pool, day_str)] = rev_entry
        written_revisions.append(rev_entry)

    all_revs = [existing_revisions[k] for k in sorted(existing_revisions)]
    catalog = {
        "schemaVersion": 1,
        "kind": "FORWARD_DATASET_CATALOG",
        "study": study_id,
        "startedMs": min(started_ms_candidates) if started_ms_candidates else 0,
        "pools": [{"pool": p, "anchorExclusive": a} for p, a in sorted(existing_pools_anchor.items())],
        "generatedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
        "revisions": all_revs,
        "historyComplete": False,
        "exactReplayReady": False,
        "cloudUploadVerified": False,
    }
    cat_path.write_text(json.dumps(catalog, indent=2) + "\n", encoding="utf-8")

    return {
        "status": "OK",
        "study": study_id,
        "studyRoot": str(study_dir),
        "poolsExported": sorted(exported_pools),
        "snapshotsExported": len(snapshots_by_pool_slot),
        "swapsExported": len(swaps_by_pool_id),
        "revisionsWritten": len(written_revisions),
        "totalRevisionsInCatalog": len(all_revs),
        "warnings": decode_warnings[:20],
    }
