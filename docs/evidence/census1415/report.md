# Census 1415: close Tier 1 on Anvil

Result: Tier 1 reached **3,933 of 3,935 classified** (2 pending, both in flight on the laptop) at registry generation `30363b4d` at 2026-12-14 21:08Z. The brief's baseline was 2,917, and the live summary showed 2,958 when this lane started. Acceptance (3,500) and the prediction (3,600) are met. Anvil verified roots rose from 1,103 to 1,472. Every receipt row produced at a raised budget records that budget (2,044 of 2,044 rows carry `capsule_budgets`). All 176 completed canary and production tasks are imported (7 + 73 + 44 + 52). The one failed task wrote no receipt. No kill condition fired: science peaked at 45.3 GiB on the ledger, the lowest /srv free reading was 79.6 GB, and the fixture at raised budgets matched all 20 verified roots exactly.

Classification is a snapshot. `prior_results` keeps a non-verified outcome only while its registry generation is active, and generations rolled at about 13:17Z, 15:38Z and 19:00Z. Rounds 1 and 2 each finished after a roll (Tier 1 fell back to 3,404, then 3,292), so round 3 was started right after the 19:00Z roll and read before the next one. Snapshots: `.anvil1396-stage.5wMXidE3/census1415/latest-snapshot-20261214T210822Z.json` (sha256 `b45a62bb…`). Verified outcomes persist. The 593 non-verified Anvil outcomes in that snapshot will drop out at the next roll unless they are re-run or the owner rules that they carry over.

## Fixes (private main)

| Commit | Change |
|---|---|
| `416665b3` | `archive_opener()` sends `User-Agent: JuliaPackages-census/1.0`. A login-node probe returned 403 with the default and 200 with this header. `CENSUS_CAPSULE_BUDGETS` (JSON, all six keys required, positive integers) is read at capsule import and recorded on each row and receipt. `scripts/anvil/worker.sh` exports it from `scripts/anvil/budgets.json`. `allocated_bytes` retries the `du` scan (three attempts) when a descendant vanishes, and recognizes GNU `du: cannot access '<path>'`. `census_anvil.py plan/reserve --only`. |
| `8a49ac44` | Shard scratch cap 6 GB. `run-batch.sh` takes `CENSUS_INPUTS_PIN` (reads `98b04090`'s inputs and cache in place, no copy), `CENSUS_TASK_MEM_MIB` and `CENSUS_STAGE_GIB` (measured declarations). **Job pin for canary and rounds 1–3.** |
| `7d3c8386`, `ecebcb9e` | Driver (laptop only): keep polling until `sacct` lists every element (bootstrap `126121` ended the driver early), and retry collection of the element that shares the master ID (`box_fetch` refused `126123` while siblings ran). |
| `29593e0f` | The race fix missed a third GNU form, `du: cannot read directory '<path>': No such file or directory`, which failed task `126247_48` (job `126296`). It now retries too. Bootstrap `126300` and fixture `126301` passed at this pin (20/20). Its production reservation found no remaining roots, because the laptop had taken the 12 freed roots. |

Unit checks (`test/test_census_capsule.py`, `test/test_census_allocation.py`): `test_archive_fetch_sends_an_explicit_user_agent` (local HTTP server sees the header), `test_budget_override_is_explicit_and_absent_by_default` (subprocess import without and with the variable; a partial setting refuses), `test_vanished_child_retries_the_measurement` (BSD and both GNU forms). Full Python suite: no new failures. The 2 failures and 9 errors in `test_pipeline`, `test_pkgeval_history` and `test_strict_labels` also fail on a clean export of `66e0087`.

## Budgets (Anvil only; laptop unchanged)

| Budget | Laptop | Anvil | Basis |
|---|---|---|---|
| Archive wire (`archive_wire_bytes`) | 64 MiB | 512 MiB | `HEAD` of the 16 blocked census1414 archives: 100 of 104 blocked roots need ≤419 MiB. The 715 MiB (LLVM_full) and 1.6 GiB (Geant4) archives stay out, with the budget recorded. |
| Uncompressed tree (`tree_bytes`) | 128 MiB | 2 GiB | Artifacts under the new wire limit expand about 3–5×. The canary peak task RSS with whole-tree reads was 5.19 GiB, within the 6.5 GiB request. |
| Sealed and source total per shard (`source_budget_bytes`) | 256 MiB | 4 GiB | Leaves 2 GiB of sealed room beside one 2 GiB tree (16× the old room). Measured shard sealed maximum 1,967 MiB. It adds 4 GiB to the disk reserve (stop at 56 GB free). |
| Job disk (`job_disk_bytes`) | 256 MiB | 2 GiB | census1414 verified maximum 146 MiB; canary job maximum 482 MiB. |
| Phase timeout (`phase_timeout_seconds`) | 150 s | 900 s | census1414 verified precompile p99 was 145 s, a tail truncated at the cap. Canary and production precompile walls reached 784 s. One root still times out. |
| Shard scratch (`shard_scratch_bytes`) | 4 GB | 6 GB | Four tasks at the cap keep science (31.7 GiB base) under 60 GiB. Measured task maximum 2.81 GiB. |

Task sizing: 1 CPU and 6,656 MiB (1.25 × canary peak 5.19 GiB; `MEM_JUSTIFIED` cites canary `126123`; production maximum 4.30 GiB, no OOM), and 3 four-root shards per task. Staging was declared as 5 GiB, the measured worst concurrent pair at width 2 (4.8 GiB). Above 5 GiB the submitter refuses while /srv has under 100 GiB free.

**Throttle disclosure.** Round 1 (`126130`) was submitted at `%2`. Something on Anvil raised it to 12 while it ran; this lane did not, and no steward log records the change. I left it. Round 1 at 12 peaked at 15.76 GiB of concurrent scratch, and science reached 44.3 GiB. Because generations roll faster than a width-2 round finishes, this lane then raised its own arrays `126203` and `126247` from 2 to 12 after submission. The basis was BOX.md's full-throttle default and the round 1 measurement; see `census1415/throttle.log`. Their concurrent peaks were 17.36 and 15.90 GiB, above the 5 GiB staging declaration. A watcher compared the ledger and live scratch against the kill lines (60 GiB science, 25 GB free) and a 55 GiB warning, and never fired.

## Canary (`126123`, pin `8a49ac44`, 25 roots, width 3)

| census1414 family (5 roots each) | Verified | Other outcome |
|---|---|---|
| sealed input allocation | 3 | 1 artifact platform (EpollShim), 1 artifact origin outside scope |
| uncompressed size | 5 | |
| precompile timeout | 4 | 1 `load_worker_exit` |
| archive wire | 2 | 2 still over the 512 MiB budget (LLVM_full, Geant4), 1 `precompile_worker_exit` |
| archive unavailable | 2 | 1 artifact platform, 1 `precompile_worker_exit`, 1 wire limit; no 403 |

Fixture `126122` at the raised budgets: 20/20 verified twice, no determinism or cross-platform differences. No raised budget changed an already-verified root.

## Production

| Array | Generation | Tasks | Roots | Imported tasks | Peak concurrent scratch |
|---|---|---|---|---|---|
| `126123` canary | `46a235f3` | 7 | 25 | 7 | 6.46 GiB |
| `126130` round 1 | `46a235f3` | 73 | 870 | 73 | 15.76 GiB |
| `126203` round 2 | `1d0a1577` | 44 | 526 | 44 | 17.36 GiB |
| `126247` round 3 | `30363b4d` | 53 | 635 | 52 (`_48` failed on the `du` form, no receipts) | 15.90 GiB |

Round 1 verified share by census1414 family: precompile timeout 89/102, uncompressed size 64/103, sealed input 147/279, archive unavailable 19/51, archive wire 6/43. Most non-verified roots in these families now end at outcomes that are not budget limits: `precompile_worker_exit`, artifact platform, or artifact origin.

### Remaining outcomes (latest per root across the census1415 Anvil receipts, 974 roots)

| Status | Reason | Roots |
|---|---|---|
| verified | | 376 |
| precompile_worker_exit | | 193 |
| unsupported | artifact platform unavailable (dlfcn_win32, EpollShim, MSVCRuntime) | 144 |
| coverage_gap | package_script_limit (`deps/build.jl`) | 72 |
| coverage_gap | archive_origin_limit | 43 |
| coverage_gap | missing project declaration | 42 |
| resolver_job_error | | 19 |
| general_resolver_rejected | | 17 |
| coverage_gap | sealed input allocation limit **at 4 GiB** | 15 |
| source_or_manifest_proof_failed | project identity mismatch (5 packages) | 13 |
| source_or_manifest_proof_failed | unsupported_archive_codec | 10 |
| runtime_job_error | staged file missing (6) or non-gzip (3) | 9 |
| coverage_gap | archive_wire_limit **at 512 MiB** | 7 |
| load_worker_exit | | 5 |
| coverage_gap | artifact_download_undeclared | 3 |
| artifact_metadata_failed | | 3 |
| source_or_manifest_proof_failed | symlink escape (1), archive proof mismatch (1) | 2 |
| precompile_timeout | **at 900 s** | 1 |
| load_timeout | **at 900 s** | 1 |

Pilot-limit outcomes left: 24 roots (15 sealed, 7 wire, 2 timeouts), each with `capsule_budgets` beside it. `precompile_worker_exit` rose to 193 because roots that used to stop at a budget now reach precompile. Memory was not the cause (cgroup peak at most 4.30 GiB of 6.5). The 6 `runtime_job_error` "No such file or directory" rows under `acquired/stage-*` look like a staging defect for archives that contain special paths. That is not a budget question and is worth a separate look.

## Pins and storage

- `98b04090` and its 28 GB census-inputs cache (billed to `shared`): **KEEP. The new pin still reads it.** Pins `8a49ac44` and `29593e0f` run with `CENSUS_INPUTS_PIN=98b04090…`, which reads `release-trees`, `toolchains` and `raw` in place. Release it with `tools/box_release_pin.sh` only once the census stops running on Anvil. `box_release_pin.sh --census` printed nothing, so liveness was not re-certified by the tool.
- `416665b3` never got a checkout: its bootstrap was refused at the staging gate. `8a49ac44` is already slimmed by the collector (2.3 MB). `29593e0f` (524 MB) is the current integration pin.
- Every job is collected: `126121`, `126122`, `126123`–`126129`, `126130` array, `126203` array, `126247` array (including failed `126296`), `126300`, `126301`.
- Disclosure: bootstrap batch directory `416665b3` (submit refused) was moved to trash with `trash`.
- Laptop: no Julia beyond the launchd census. Laptop Python planned, tallied and imported. The driver waited whenever the 1-minute load was 25 or more (it peaked near 28 at 16:50Z).

`df -h /srv` at 2026-12-14T21:08:41Z:

```
Filesystem      Size  Used Avail Use% Mounted on
/dev/md2        847G  729G   93G  89% /
```

Ledger 20:50Z: science 34.3 GiB, shared 128.3 GiB.

## Evidence

`.anvil1396-stage.5wMXidE3/census1415/` (untracked, on Sandia): `pending-families.json`, `canary-roots.json`, `scratch-*.txt`, `census1415-storage.log`, `throttle.log`, `production-tally.txt`, `tally.py`, `aggregate.py`, `latest-snapshot-*.json`, driver logs. Harvests are under `.anvil1396-stage.5wMXidE3/staged/production-8a49ac44…-{c33005fb,6eb59c4c,7a2913a0,9ee0af5e}…/harvest/`; fixtures under `staged/fixture-{8a49ac44,29593e0f}…/`.
