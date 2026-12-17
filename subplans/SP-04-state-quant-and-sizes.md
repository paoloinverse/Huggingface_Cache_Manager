# SP-04 — State Classifier, Quantization Parser, Size Accounting

| Field | Value |
|---|---|
| **Wave** | 1 (Foundation) |
| **Milestones** | M3 |
| **Depends on** | SP-03 |
| **Blocks** | SP-05 … SP-09 |
| **Status** | ✅ Done (2026-12-17) — see tracking.md LOG |

## Goal
Turn raw filesystem facts into the five things the UI shows: **state** (green/amber/red), **quantizations**, **sizes** (logical / shared / exclusive / unique), **problems list**, and the finished `scan_cache()` entry point that produces a complete `CacheScan`.

## Read first
Master plan §4.3 (states, quant heuristics), §5.1–5.2 (what is displayed). `00-index.md` contracts.

## Deliverables
| Path | Content |
|---|---|
| `src/hf_analyst/scanner.py` | sections "State", "Quants", "Sizes", "scan_cache": `classify_state()`, `detect_quants()`, `compute_sizes()`, `scan_model()`, `scan_cache()`, plus `format_bytes(n) -> str` helper |
| `tests/test_state.py`, `tests/test_quants.py`, `tests/test_scan_cache.py` | unit + integration tests |

## Requirements

### State classifier
1. `classify_state(model_dir, files, chains, blobs, locks) -> tuple[CacheState, list[str]]`. Precedence (first match wins), each producing a problem string:

   | # | Condition | State | problem text (prefix) |
   |---|---|---|---|
   | 1 | `models--*` dir unreadable | `ABORTED` | `"unreadable model directory"` |
   | 2 | any snapshot chain `LOOP` or `DENIED` | `ABORTED` | `"symlink loop:"` / `"permission denied:"` |
   | 3 | any snapshot chain `BROKEN` (dangling target) | `ABORTED` | `"broken symlink:"` |
   | 4 | `refs/*` exists but `snapshots/<commit>` missing/empty | `ABORTED` | `"ref points to missing snapshot:"` |
   | 5 | no `snapshots/` and no `refs/` and no `blobs/` (foreign dir) | `UNKNOWN` | `"not a Hugging Face model directory"` |
   | 6 | any `*.incomplete` in model `blobs/`, hub store for this model, or `*.incomplete` referenced by a lock | `PARTIAL` | `"incomplete download:"` |
   | 7 | active lock files in `hub/.locks/<models--…>/` (`*.lock`) — active = lock file newer than 60 s? **No:** presence alone → `PARTIAL` | `PARTIAL` | `"download lock present:"` |
   | 8 | `snapshots/` empty and no refs | `ABORTED` | `"empty snapshots directory"` |
   | 9 | zero weight files among resolved files (and at least one snapshot) | `ABORTED` | `"no weight files found"` |
   | 10 | otherwise | `COMPLETE` | — |

   `locks` = list of lock paths for this model (from `hub/.locks/<models--…>/` and `<model_dir>/*.lock` if any). `UNKNOWN` also when `snapshots/` exists but has no commit subdirectories.
2. `problems` is always populated for non-`COMPLETE` states, human readable, ≤ 5 entries per model (collapse the rest to `"… and N more"`).
3. Lock age must be exposed separately: `ModelEntry.lock_files` plus a `stale_locks` list where mtime older than 24 h (informational only, does not change state).

### Quantization detection
4. `GGUF_QUANT_RE`: ordered alternation covering at least
   `IQ1_S, IQ1_M, IQ2_XXS, IQ2_XS, IQ2_S, IQ2_M, IQ3_XXS, IQ3_XS, IQ3_S, IQ3_M, IQ4_NL, IQ4_XS, Q2_K_S, Q2_K, Q3_K_S, Q3_K_M, Q3_K_L, Q4_0, Q4_1, Q4_K_S, Q4_K_M, Q5_0, Q5_1, Q5_K_S, Q5_K_M, Q6_K, Q8_0, Q8_K, MXFP4, TQ1_0, TQ2_0, F32, F16, BF16, FP8`
   matched **case-insensitively** on the file's basename without extension; longest match first (`Q4_K_M` before `Q4_K` before `Q4`); also accept `-UD-Q8_K_XL` style (prefix text before the token is ignored, token `Q8_K_XL` is matched by `Q8_K` + suffix tolerated — document the chosen canonical label).
5. `mmproj` files: `mmproj-BF16.gguf` → quant `BF16` on the file, but excluded from `ModelEntry.quantizations` **if** at least one non-mmproj weight file exists (keep them if they are the only weights). Record them in `FileEntry.quant`.
6. Transformers / safetensors: read `<snapshot>/config.json` (only if ≤ 256 KiB, JSON parse errors tolerated) →
   - `quantization_config.quant_method` in {`awq`,`gptq`,`bitsandbytes`,`fp8`,`compressed-tensors`,`mxfp4`,`exl2`,`hqq`} → label `AWQ`, `GPTQ`, `BNB`, `FP8`, `COMPRESSED`, `MXFP4`, `EXL2`, `HQQ` (append `-4bit`/`-8bit` when `bits`/`load_in_4bit` says so);
   - else `torch_dtype`/`dtype` ∈ {`float16`,`bfloat16`,`float32`} → `FP16`, `BF16`, `FP32`.
   - `config.json` absent → `["unknown"]`, `primary_quant="unknown"` (not an error).
7. `detect_quants(files, model_dir) -> tuple[list[str], str]`: `quantizations` sorted, deduped, deterministic (GGUF tokens in canonical order then transformers label); `primary_quant` = quant of the largest weight file (ties → alphabetical). No weights → `([], "unknown")`.
8. `is_weight` extension list: `.safetensors .bin .gguf .pt .pth .onnx .h5 .msgpack .ot`.

### Sizes
9. `compute_sizes(files, blob_index) -> (size_logical, size_shared, size_exclusive)`:
   - distinct real blobs reachable from snapshot entries, each counted once (`size_logical`);
   - `size_shared` = sum of those blobs whose `BlobRef.refcount > 1`;
   - `size_exclusive = size_logical - size_shared`;
   - broken/denied entries contribute 0.
10. `CacheScan.total_unique_bytes` = sum of `st_size` of every real blob file counted once across the whole cache (model blobs + hub store, orphan hub blobs included) — must match `du -sb --apparent-size` of the cache to within sidecar sizes.
11. `CacheScan.total_logical_bytes` = sum of `model.size_logical` (counts a shared blob per model — deliberately larger than unique).
12. `format_bytes(n)`: `B`, `KiB`, `MiB`, `GiB`, `TiB`, 1 decimal for ≥ 1 KiB, `"0 B"` for 0.

### scan_cache
13. `scan_model(model_dir, mounts, blob_index, config) -> ModelEntry` and `scan_cache(cache_root, config=None, mounts=None) -> CacheScan`:
    - `discover_cache_root` + `probe_cache_root` → `read_only`, `external_symlink` per model, `storage_tier` via `config.tier_for(real_path)`, `mount` via `mounts.for_path(real_path)`;
    - models sorted by `repo_id.lower()`; `hub_blobs` from `build_blob_index`;
    - `duration_s`, `scanned_at` (timezone-aware UTC), `warnings` (everything non-fatal), `source` (discovery rule);
    - **never raises**: wrap the whole body and on unexpected `Exception` return an empty `CacheScan` with the traceback summary in `warnings` (log full traceback to `logging`).
14. `--json` dump support: `python -m hf_analyst.scan <cache_root>` prints `CacheScan.to_json()` (small `if __name__ == "__main__"` block; the real CLI arrives in SP-06/SP-10).
15. Logging: module logger `hf_analyst.scanner`, `INFO` per model (repo_id, state, sizes, hops histogram), `DEBUG` per file.

## Acceptance criteria
- [ ] `pytest tests/test_state.py tests/test_quants.py tests/test_scan_cache.py -q` passes
- [ ] On the live cache: 4 models, all `COMPLETE`, `total_unique_bytes` ≈ `du -sb` of `.cache/huggingface/hub` (within 1 %), `shared` blob `537fac73…` accounted in `size_shared` of both models, scan < 3 s
- [ ] On `partial_cache`: state `PARTIAL` with problem `incomplete download:`; on `broken_cache`: `ABORTED` with `broken symlink:`
- [ ] `gguf_cache`: quantizations include `Q8_0` and `BF16`, `primary_quant == "Q8_0"`
- [ ] `classic_cache`: `primary_quant` from `config.json` (`FP16`/`BF16`)

## Test plan
`test_state.py`: all 10 precedence rows individually + two conflicting rows (broken + incomplete → `ABORTED`); foreign dir → `UNKNOWN`; stale lock flagged but state unchanged.
`test_quants.py`: token table driven test for every token; longest-match (`Q4_K_M` not `Q4`); `Q8_K_XL`; `mmproj-BF16` exclusion; transformers `quantization_config` variants; missing/invalid `config.json`; no weights.
`test_scan_cache.py`: `classic_cache`, `shared_blob_cache`, `gguf_cache`, `partial_cache`, `broken_cache`, `external_model_cache` (tier `COLD` when config points at its target), `realcache` (marker, skipped if absent), JSON round-trip, and a monkeypatched `OSError` inside `scan_model` → `scan_cache` still returns.

## Out of scope
UI, operations. `trees/<commit>.json` parsing (not needed — snapshot dirs are authoritative).

## Risks & notes
- `trees/<commit>.json` exists in the live cache but is **not** required: snapshots are the truth. Do not read it for sizes (it lists sizes of files that may not be downloaded).
- The live cache's `.locks/` directory is maintained by Unsloth Studio (`studio-main.lock`, `studio-main.json`) — these are not HF download locks per se; still classify as lock files, and **never delete** `.locks/` entries from another tool (SP-09 only removes `.locks/<models--…>` when that model itself is deleted).
- `du` on the live cache takes ~10 s; the acceptance test should use `os.scandir` sums in Python, not shell `du`.

## Handoff
Publish the baseline table (4 models, states, sizes, quants) in `tracking.md` — SP-05/SP-10 reuse it.
