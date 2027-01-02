"""Split the suite across CI runners by test FILE (2026-11-01).

`GRAPHBAN_TEST_SHARD=k/N` (1-based) keeps only the files packed into shard k of N. Unset,
everything runs: local runs and any job that does not ask are unaffected.

Packing is largest-first onto the least-loaded shard, by the per-file seconds in
`shard_weights.json` (measured setup+call in a SERIAL Postgres run — see REFRESHING below).
A file that is not in the weights yet gets the median weight, so a new test file still lands
in exactly one shard; refresh the weights when the split drifts out of balance. Every shard
computes the same partition from the same collected file list, which is what makes "exactly
one shard" hold without the shards talking to each other.

By file, not by test, so a module's fixtures are built once per run, not once per shard.

A typed median is not a weight (GRPH-2630). A file is unweighted when it has no entry OR its
entry equals the table median (rounded as the file stores it): `partition` already gives an
unknown file the median, so typing it changes nothing about the split. The median of an
odd-sized table is always one of its entries, so at least one measured file sits there too;
the limit of 25 absorbs those, and the check calls them "possibly not measured", not guesses.
Measure the file as below instead.

Pytest no longer fails a pull request for that count (GRPH-2771). The count is main's, so a
PR that adds one unweighted file while main already has 25 stays green. CI names that PR's
own new unweighted files in the job summary. When main's count passes 25, CI files one
maintenance item to refresh the weights and does not file a second while that item is open.

REFRESHING (GRPH-1903). Time one SERIAL Postgres process over a large selection of files,
summing `report.duration` where `report.when in ("setup", "call")`, and keep the median of
three passes. Two ways to get a number that looks measured and is not:

- Not `-n 4`. This docstring used to say "4 workers", and that was never the committed
  scale: three seats measured a small `-n 4` selection 2.4x-7.6x off the committed values
  and not consistently in one direction, so it is contention noise, not a scale.
- Not one file at a time. Session-scoped setup lands on whichever file pays it, so a file
  measured ALONE reads heavy: `tests/test_stale_blocker.py` is 5.91s alone and 2.13s inside
  a 35-file session. CI runs ~173 files per shard in one `-n auto` process, so the
  in-session figure is the CI-faithful one.

The committed numbers are one scale as of 2026-12-11 (GRPH-2405): every file was re-measured
in one refresh, replacing the older mixed-scale table (which ran 0.56x-8.31x against a
2026-11-24 measurement). Three full-suite passes (all 619 files, 10011 tests, each ~51 min),
each a serial `pytest tests` in its own Postgres 16 container, run side by side on an
18-core host; the committed figure is the per-file median of the three. The whole table sums
to ~3070s, so it is about 3.3x the old one: compare a new file's weight against this table,
not against an older one. Across the three passes no file over 0.5s varied by more than 2.9x.
Appending today's measurements to these is mixing scales again, so when the split actually
drifts, re-measure the whole file in one pass instead of appending to it.

Two files landed on main after that refresh and are put on its scale, not appended raw. Each
was measured in three serial Postgres passes of a 35-file session (itself plus the same 34
other files), and its median divided by what those 34 summed to against their committed
weights:

- `tests/test_drain_merger_lease.py`: 4.46/5.40/5.58s (median 5.40), the 34 at 0.71x, so
  5.40/0.71 = 7.57.
- `tests/test_drain_spend.py`: 2.47/2.34/1.92s (median 2.34), the 34 at 0.703x, so
  2.34/0.703 = 3.33. Main carried it at 0.3, appended to the older table.
- `tests/test_drains_join.py`: 2.331/2.106/2.809s. Each pass divided by that pass's
  34-file ratio (1.276/1.318/1.550, the third pass ran slower) is 1.827/1.598/1.813,
  median 1.81.
- `tests/test_reservation_shrink.py`: 3.567/4.640/4.282s on the same passes, scaled to
  2.796/3.520/2.763, median 2.80. The two together were the 26th and 27th files with no
  weight, two past the budget of 25.
- `tests/test_drains_merger_gh.py`: 3.393/3.451/3.498s (median 3.451), the 34 at 1.76x, so
  3.451/1.76 = 1.96. Adding the file put the unweighted count at 26, one past the budget.
- `tests/test_decompose_view_existence.py`: 0.957/0.858/0.804s (median 0.858). Three
  serial Postgres passes beside 34 reference files in the 1.2s–3.0s band (committed
  sum 63.06). The references ran at 1.007x, 0.975x and 0.944x, so each pass divided
  by that pass's ratio is 0.95/0.88/0.85, median 0.88. Adding the file had put the
  unweighted count at 26, one past the budget of 25.

On 2026-12-17 the 26 files that still had no weight were put on that same scale,
not appended raw. One serial Postgres session held those 26 plus 34 reference
files whose committed weights sit between 1.2s and 3.0s (sum 63.89). Three
passes; the references ran at 1.320x, 1.252x and 1.305x, so each new file's
median setup+call was divided by 1.305.

Two files were already in the table at the flat median (3.12), so that session
left them unmeasured. GRPH-2628 weighed only those two, on this same scale:
three serial Postgres passes beside the same 34 reference files (committed sum
63.89). The references ran at 1.316x, 1.272x and 1.303x, so each median
setup+call was divided by 1.303.

- `tests/test_collision_shared_files.py`: 3.58/3.53/3.73s (median 3.58), so
  3.58/1.303 = 2.75.
- `tests/test_reservation_shrink.py`: 3.62/3.65/3.89s (median 3.65), so
  3.65/1.303 = 2.80. The same file, measured again, lands on the same 2.80.

On 2026-12-22 `tests/test_machine_repos.py` was the file that put the unweighted
count at 26. Three serial Postgres passes beside 34 reference files in the
1.2-3.0 band nearest 1.88s (committed sum 63.26). Each pass divided by that
pass's ratio (0.990/0.948/0.960) is 1.314/1.397/1.545, median 1.40.

On 2026-12-22 `tests/test_completeness_resolved.py` was the file that put the
unweighted count at 26. Three serial Postgres passes beside the same 34
reference files (committed sum 63.26), 268 passed each pass: 2.857/2.691/2.770s.
The references ran at 0.9895x, 0.9472x and 0.9695x, so each pass divided by
that pass's ratio is 2.888/2.842/2.857, median 2.86.

On 2026-12-22 `tests/test_prd_ref_in_project.py` was the file that put the
unweighted count at 26. Three serial Postgres passes beside the same 34
reference files (committed sum 63.26), 261 passed each pass: 0.678/0.838/0.571s.
The references ran at 0.9617x, 0.9338x and 0.9399x, so each pass divided by
that pass's ratio is 0.705/0.898/0.607, median 0.70.

On 2026-12-22 `tests/test_decompose_split_dependencies.py` (GRPH-2730) was the
file that put the unweighted count at 26. Three serial Postgres passes beside
the same 34 reference files (committed sum 63.26), 264 passed each pass:
1.154/1.408/1.368s. The references ran at 0.7951x, 0.7930x and 0.7732x, so each
pass divided by that pass's ratio is 1.451/1.776/1.769, median 1.77.

On 2026-12-22 `tests/test_decompose_touchpoints_existing_view.py` was the file
that put the unweighted count at 26. Three serial Postgres passes beside 34
reference files in the 1.2-3.0 band nearest 1.88s (committed sum 63.26):
4.306/3.603/3.704s. The references ran at 0.9272x, 0.9170x and 0.9192x, so
each pass divided by that pass's ratio is 4.644/3.929/4.030, median 4.03.

On 2026-12-22 `tests/test_sign_off_hand_pushed_head.py` (GRPH-2739) was the
file that put the unweighted count at 26. Three serial Postgres passes beside
34 reference files in the 1.2-3.0 band nearest 1.88s (committed sum 63.27),
263 passed each pass: 1.937/1.692/1.709s. The references ran at 1.0596x,
1.0468x and 1.0392x, so each pass divided by that pass's ratio is
1.828/1.617/1.645, median 1.64.

On 2026-12-22 `tests/test_drain_tokens.py` (GRPH-2632) was the file that put
the unweighted count at 26. Three serial Postgres passes beside the same 34
reference files (committed sum 63.27), 279 passed each pass: 8.209/7.938/8.082s.
The references ran at 0.7159x, 0.7485x and 0.7426x, so each pass divided by
that pass's ratio is 11.467/10.605/10.884, median 10.88.

On 2026-12-22 the 23 files that still had no entry were put on that same
scale, not appended raw (GRPH-2752). One serial Postgres session held those
23 plus the same 34 reference files (committed sum 63.27).
`tests/test_get_prd.py` was collected first, so session setup landed on a
reference. Three passes, 465 passed each: the references ran at 1.0101x,
1.0695x and 1.1025x. Each new file's setup+call was divided by that pass's
ratio, and the committed figure is the median of the three. Two pairs round
to the same hundredth; the scaled triples are not one typed default.

- `tests/test_bench_snapshot.py`: 2.632/2.711/2.730s, scaled 2.606/2.535/2.476, median 2.54.
- `tests/test_bench_snapshot_publish.py`: 1.479/1.391/1.386s, scaled 1.464/1.301/1.257, median 1.30.
- `tests/test_bench_snapshot_schema.py`: 1.785/1.728/1.810s, scaled 1.768/1.616/1.642, median 1.64.
- `tests/test_bench_snapshot_terms.py`: 1.919/2.029/2.151s, scaled 1.900/1.897/1.951, median 1.90.
- `tests/test_bench_snapshot_validity.py`: 0.666/0.793/0.776s, scaled 0.659/0.741/0.703, median 0.70.
- `tests/test_box_channel.py`: 1.135/1.345/1.387s, scaled 1.124/1.257/1.258, median 1.26.
- `tests/test_cycle_item_reads.py`: 1.774/1.683/1.744s, scaled 1.757/1.574/1.582, median 1.58.
- `tests/test_decompose_new_names.py`: 1.013/0.885/1.176s, scaled 1.003/0.828/1.067, median 1.00.
- `tests/test_delegation_brief_found_bug.py`: 0.633/0.510/0.627s, scaled 0.627/0.477/0.569, median 0.57.
- `tests/test_drain_rate_limit_notice.py`: 0.889/1.129/1.353s, scaled 0.880/1.055/1.227, median 1.06.
- `tests/test_drains_capability.py`: 1.379/1.455/1.779s, scaled 1.365/1.360/1.613, median 1.36.
- `tests/test_drains_hosts.py`: 1.187/1.856/1.715s, scaled 1.175/1.735/1.555, median 1.56.
- `tests/test_github_app.py`: 10.923/11.212/12.216s, scaled 10.814/10.483/11.081, median 10.81.
- `tests/test_github_rate_limits.py`: 2.749/2.665/2.856s, scaled 2.722/2.492/2.590, median 2.59.
- `tests/test_grill_cost_dimension.py`: 2.415/3.340/2.791s, scaled 2.391/3.123/2.531, median 2.53.
- `tests/test_item_backport.py`: 1.245/1.372/1.370s, scaled 1.233/1.283/1.242, median 1.24.
- `tests/test_item_repo.py`: 1.014/1.059/1.115s, scaled 1.004/0.990/1.011, median 1.00.
- `tests/test_prd_link_triage.py`: 1.733/1.777/1.813s, scaled 1.716/1.662/1.644, median 1.66.
- `tests/test_project_link_refusal_hint.py`: 3.396/4.080/3.813s, scaled 3.362/3.815/3.459, median 3.46.
- `tests/test_project_repos.py`: 1.350/1.501/1.754s, scaled 1.337/1.404/1.591, median 1.40.
- `tests/test_reservation_waits.py`: 1.032/1.456/1.439s, scaled 1.022/1.361/1.305, median 1.30.
- `tests/test_review_head_commit.py`: 2.075/2.494/2.433s, scaled 2.055/2.332/2.207, median 2.21.
- `tests/test_spec_ids.py`: 6.845/6.865/6.888s, scaled 6.777/6.419/6.248, median 6.42.

On 2026-12-22 `tests/test_decompose_p138.py` (GRPH-2740) was the file that
put the unweighted count at 26. Three serial Postgres passes beside 34
reference files in the 1.2-3.0 band nearest 1.88s (committed sum 63.27),
263 passed each pass: 0.509/0.547/0.524s. The references ran at 1.0262x,
0.9731x and 0.9545x, so each pass divided by that pass's ratio is
0.496/0.562/0.549, median 0.55.

On 2026-12-22 `tests/test_diagram_citations.py` (GRPH-2705) had no entry.
Three serial Postgres passes beside 34 reference files in the 1.2-3.0 band
nearest 1.88s (committed sum 63.18). `tests/test_get_prd.py` was collected
first, so session setup landed on a reference. 263 passed each pass:
0.703/0.764/0.756s. The references ran at 0.8503x, 0.8080x and 0.8213x, so
each pass divided by that pass's ratio is 0.827/0.945/0.920, median 0.92.

On 2026-12-22 `tests/test_item_prd_shared_stored_id.py` was the file that put
the unweighted count at 26. Three serial Postgres passes beside the same 34
reference files (committed sum 63.26), 265 passed each pass: 3.532/2.952/2.971s.
The references ran at 0.7641x, 0.7826x and 0.7694x, so each pass divided by
that pass's ratio is 4.623/3.772/3.861, median 3.86.

On 2026-12-24 the 24 files that still had no entry were put on that same
scale, not appended raw (GRPH-2901). One serial Postgres session held those
24 plus 34 reference files in the 1.2-3.0 band nearest 1.88s (committed sum
63.18). `tests/test_bench_snapshot_terms.py` was collected first, so session
setup landed on a reference. Three passes, 531 passed each: the references ran
at 2.4614x, 1.3302x and 1.3087x (the first pass shared a loaded host). Each new
file's setup+call was divided by that pass's ratio, and the committed figure is
the median of the three.

- `tests/test_approved_diagram.py`: 0.496/0.209/0.201s, scaled 0.201/0.157/0.153, median 0.16.
- `tests/test_background_loop_names.py`: 2.120/0.904/1.256s, scaled 0.861/0.680/0.960, median 0.86.
- `tests/test_blocks.py`: 6.138/3.798/2.364s, scaled 2.494/2.855/1.807, median 2.49.
- `tests/test_brief_query_count.py`: 11.111/7.075/4.741s, scaled 4.514/5.319/3.623, median 4.51.
- `tests/test_ci_workflow.py`: 1.820/1.257/1.295s, scaled 0.739/0.945/0.989, median 0.95.
- `tests/test_clustering_symbols.py`: 1.449/0.838/0.983s, scaled 0.589/0.630/0.751, median 0.63.
- `tests/test_collision_review_hold.py`: 4.314/3.242/3.882s, scaled 1.753/2.437/2.966, median 2.44.
- `tests/test_decompose_blocks.py`: 2.810/1.407/2.315s, scaled 1.142/1.057/1.769, median 1.14.
- `tests/test_decompose_corpus.py`: 28.235/21.907/20.131s, scaled 11.471/16.469/15.382, median 15.38.
- `tests/test_decompose_example_symbols.py`: 2.761/1.881/1.228s, scaled 1.122/1.414/0.939, median 1.12.
- `tests/test_installations_record.py`: 2.605/2.063/1.058s, scaled 1.058/1.551/0.809, median 1.06.
- `tests/test_items_prd_project.py`: 1.716/2.020/0.777s, scaled 0.697/1.519/0.594, median 0.70.
- `tests/test_judge_refresh_lock.py`: 3.303/3.129/1.336s, scaled 1.342/2.352/1.021, median 1.34.
- `tests/test_key_adoption.py`: 7.807/6.020/3.554s, scaled 3.172/4.526/2.716, median 3.17.
- `tests/test_key_idle.py`: 5.862/5.461/2.382s, scaled 2.381/4.105/1.821, median 2.38.
- `tests/test_key_owners.py`: 10.533/8.707/4.622s, scaled 4.279/6.546/3.532, median 4.28.
- `tests/test_measured_cache.py`: 7.559/3.926/1.787s, scaled 3.071/2.951/1.366, median 2.95.
- `tests/test_prd_shared_stored_id.py`: 15.315/8.788/3.472s, scaled 6.222/6.606/2.653, median 6.22.
- `tests/test_project_sync_flush_budget_raw.py`: 3.437/2.008/1.049s, scaled 1.396/1.510/0.802, median 1.40.
- `tests/test_project_sync_payload_bulk.py`: 13.524/9.511/5.991s, scaled 5.494/7.150/4.577, median 5.49.
- `tests/test_red_hold_bounce.py`: 4.147/3.078/1.570s, scaled 1.685/2.314/1.199, median 1.68.
- `tests/test_sessions.py`: 8.120/6.627/2.986s, scaled 3.299/4.982/2.282, median 3.30.
- `tests/test_shard_refresh_item.py`: 4.199/4.198/1.953s, scaled 1.706/3.156/1.493, median 1.71.
- `tests/test_watcher_opt_in_default.py`: 4.225/3.075/1.562s, scaled 1.716/2.312/1.194, median 1.72.

On 2026-12-24 `tests/test_installation_sync.py` (GRPH-2846) was the one file on main
with no entry (GRPH-2907). Main's count was 3 then, not over 25: that file plus two
measured files sitting on the median 2.9. Three serial Postgres passes beside the same
34 reference files (committed sum 63.18), `tests/test_get_prd.py` collected first, 322
passed each pass: 6.182/8.526/7.554s. The references ran at 1.2209x, 1.5385x and
1.3667x, so each pass divided by that pass's ratio is 5.064/5.542/5.527, median 5.53.
The entry makes the table 720 long, so its median moves from 2.9 to 2.91 and the count
is 2: `tests/test_tls_ca.py` and `tests/test_watcher_opt_in_on_approval.py`, both
measured in the 2026-12-11 refresh.

On 2026-12-25 the 24 files that still had no entry were put on that same
scale, not appended raw (GRPH-3078). Main's count was 26 then: those 24 plus
`tests/test_prd_status_union.py` and `tests/test_wait_autolink.py`, measured
files sitting on the median 2.92. One serial Postgres session held the 24 plus
34 reference files in the 1.2-3.0 band nearest 1.88s (committed sum 63.18).
`tests/test_get_prd.py` was collected first, so session setup landed on a
reference. Three passes, 787 passed each, on a host at load ~100: the
references ran at 1.7059x, 3.1885x and 3.3093x. Each new file's setup+call was
divided by that pass's ratio, and the committed figure is the median of the
three. The entries make the table 750 long, so its median moves to 2.9 and the
count is 2: `tests/test_one_item_per_branch.py` and
`tests/test_sync_credential.py`, entries already in the table at 2.9.

- `tests/test_block_pieces.py`: 13.709/12.829/26.519s, scaled 8.037/4.024/8.014, median 8.01.
- `tests/test_blocked_to_review_blocker.py`: 3.491/2.673/3.946s, scaled 2.046/0.838/1.192, median 1.19.
- `tests/test_citations.py`: 8.554/7.651/8.175s, scaled 5.014/2.400/2.470, median 2.47.
- `tests/test_decompose_list_split.py`: 1.992/1.788/1.883s, scaled 1.168/0.561/0.569, median 0.57.
- `tests/test_diagrams.py`: 0.543/2.522/0.525s, scaled 0.318/0.791/0.159, median 0.32.
- `tests/test_gitlab.py`: 8.665/10.923/8.896s, scaled 5.080/3.426/2.688, median 3.43.
- `tests/test_hold_reasons.py`: 3.679/2.695/3.468s, scaled 2.157/0.845/1.048, median 1.05.
- `tests/test_installation_project.py`: 2.059/1.903/2.423s, scaled 1.207/0.597/0.732, median 0.73.
- `tests/test_installation_publish.py`: 8.461/24.835/10.769s, scaled 4.960/7.789/3.254, median 4.96.
- `tests/test_item_holder_model.py`: 1.438/1.429/1.659s, scaled 0.843/0.448/0.501, median 0.50.
- `tests/test_item_version.py`: 17.317/14.917/36.393s, scaled 10.151/4.678/10.997, median 10.15.
- `tests/test_live_stage.py`: 2.832/2.744/3.590s, scaled 1.660/0.860/1.085, median 1.08.
- `tests/test_open_item_loads.py`: 9.303/8.135/9.222s, scaled 5.454/2.551/2.787, median 2.79.
- `tests/test_origin_app.py`: 38.983/31.101/20.500s, scaled 22.852/9.754/6.195, median 9.75.
- `tests/test_outside_review.py`: 0.555/0.397/0.534s, scaled 0.325/0.124/0.161, median 0.16.
- `tests/test_project_link_prds.py`: 30.134/25.350/53.969s, scaled 17.665/7.950/16.308, median 16.31.
- `tests/test_recheck_hunks.py`: 21.710/13.792/15.476s, scaled 12.727/4.325/4.677, median 4.68.
- `tests/test_review_siblings.py`: 5.205/5.408/5.812s, scaled 3.051/1.696/1.756, median 1.76.
- `tests/test_search_items_cost.py`: 5.796/22.616/6.521s, scaled 3.398/7.093/1.970, median 3.40.
- `tests/test_spec_guidance.py`: 4.309/5.566/10.249s, scaled 2.526/1.746/3.097, median 2.53.
- `tests/test_spec_reader_documents.py`: 2.420/2.941/2.534s, scaled 1.418/0.923/0.766, median 0.92.
- `tests/test_spec_store.py`: 9.502/9.959/9.813s, scaled 5.570/3.123/2.965, median 3.12.
- `tests/test_spec_store_s3.py`: 3.282/3.304/3.211s, scaled 1.924/1.036/0.970, median 1.04.
- `tests/test_sqlite_test_sync.py`: 0.288/0.416/0.343s, scaled 0.169/0.131/0.104, median 0.13.

Later on 2026-12-25 three files that had landed since had no entry (GRPH-3085). Main's
count was 5 then, not over 25: those three plus the two at 2.9 named above. Three serial
Postgres passes beside the same kind of 34 reference files (committed sum 63.18),
`tests/test_get_prd.py` collected first, 357 passed each pass. The passes overlapped, each
in its own container on an 18-core host at load 4-8. The references ran at 1.3442x,
1.4334x and 1.4249x; each new file's setup+call was divided by that pass's ratio, and the
committed figure is the median of the three.

- `tests/test_answer_wait_does_not_block.py`: 2.124/2.328/2.322s, scaled 1.580/1.624/1.629, median 1.62.
- `tests/test_decompose_gban_commands.py`: 9.701/11.723/11.733s, scaled 7.217/8.178/8.234, median 8.18.
- `tests/test_health_collation.py`: 1.954/1.878/1.986s, scaled 1.454/1.310/1.394, median 1.39.

Later again on 2026-12-25 three more files had landed with no entry (GRPH-3090). Main's
count was 5, not over 25: those three plus the two at 2.9. Same method and the same
committed sum for the 34 references (63.18), 353 passed each pass, passes overlapping in
their own containers on an 18-core host at load 9-15. The references ran at 1.9884x,
1.9595x and 1.9877x; each new file's setup+call was divided by that pass's ratio, and the
committed figure is the median of the three.

- `tests/test_mcp_oauth_discovery.py`: 5.921/5.885/5.908s, scaled 2.978/3.003/2.972, median 2.98.
- `tests/test_oauth_clients.py`: 10.174/9.494/10.202s, scaled 5.116/4.845/5.133, median 5.12.
- `tests/test_outside_review_doc.py`: 0.696/0.612/0.718s, scaled 0.350/0.312/0.361, median 0.35.

On 2026-12-27 the 24 files that still had no entry were put on that same scale, not
appended raw (GRPH-3191). Main's count was 26 then: those 24 plus
`tests/test_one_item_per_branch.py` and `tests/test_sync_credential.py`, entries at the
median 2.9 since before the 2026-12-25 refresh. This session measured those two as well,
so each now carries its own figure. One serial Postgres session held the 26 plus 34
reference files in the 1.2-3.0 band nearest 1.88s (committed sum 63.18).
`tests/test_get_prd.py` was collected first, so session setup landed on a reference.
Three passes, 767 passed each, overlapping in their own containers on a 32-core host at
load 3-6. The references ran at 1.2662x, 1.2662x and 1.2563x; each
new file's setup+call was divided by that pass's ratio, and the committed figure is the
median of the three. The entries make the table 781 long, so its median moves to 2.91 and
the count is 2: `tests/test_tls_ca.py` and `tests/test_watcher_opt_in_on_approval.py`,
measured in the 2026-12-11 refresh.

- `tests/test_arbiter_key.py`: 14.707/15.248/14.181s, scaled 11.616/12.043/11.287, median 11.62.
- `tests/test_attestation_recorded_at.py`: 1.283/1.517/1.050s, scaled 1.013/1.198/0.836, median 1.01.
- `tests/test_audit_export.py`: 4.721/4.944/5.053s, scaled 3.728/3.904/4.022, median 3.90.
- `tests/test_branch_protection_scan.py`: 3.450/3.165/3.696s, scaled 2.725/2.499/2.942, median 2.73.
- `tests/test_ci_pull_refused_repos.py`: 17.829/17.778/17.607s, scaled 14.081/14.040/14.015, median 14.04.
- `tests/test_compliance_scans.py`: 8.838/8.671/9.071s, scaled 6.980/6.848/7.220, median 6.98.
- `tests/test_decompose_create_speed.py`: 3.053/3.550/3.223s, scaled 2.411/2.804/2.565, median 2.57.
- `tests/test_decompose_tool_name_files.py`: 5.307/4.794/5.120s, scaled 4.191/3.787/4.075, median 4.08.
- `tests/test_oauth_access.py`: 5.655/5.711/5.942s, scaled 4.466/4.511/4.729, median 4.51.
- `tests/test_oauth_approval.py`: 3.240/3.208/3.319s, scaled 2.559/2.534/2.642, median 2.56.
- `tests/test_oauth_connections.py`: 2.453/2.478/2.342s, scaled 1.937/1.957/1.864, median 1.94.
- `tests/test_oauth_tokens.py`: 3.345/3.274/3.454s, scaled 2.642/2.586/2.750, median 2.64.
- `tests/test_outside_review_drains.py`: 4.319/4.431/4.247s, scaled 3.411/3.500/3.380, median 3.41.
- `tests/test_outside_review_no_ci.py`: 4.849/4.952/4.981s, scaled 3.830/3.911/3.965, median 3.91.
- `tests/test_person_independence.py`: 2.523/2.519/2.255s, scaled 1.993/1.990/1.795, median 1.99.
- `tests/test_pr_verdict.py`: 7.457/7.745/7.432s, scaled 5.890/6.117/5.915, median 5.92.
- `tests/test_question_subjects.py`: 2.611/2.491/2.950s, scaled 2.062/1.968/2.348, median 2.06.
- `tests/test_review_seat_key.py`: 9.752/9.847/9.535s, scaled 7.702/7.777/7.590, median 7.70.
- `tests/test_rulings.py`: 13.407/13.025/13.339s, scaled 10.589/10.287/10.618, median 10.59.
- `tests/test_rulings_summary.py`: 3.864/3.889/4.055s, scaled 3.052/3.071/3.228, median 3.07.
- `tests/test_scan_inventory.py`: 5.790/6.070/5.742s, scaled 4.573/4.794/4.570, median 4.57.
- `tests/test_seat_launch_record.py`: 2.725/2.244/2.102s, scaled 2.152/1.772/1.673, median 1.77.
- `tests/test_sign_off_recorded_at.py`: 0.927/1.165/0.787s, scaled 0.732/0.920/0.626, median 0.73.
- `tests/test_stack_publish.py`: 8.212/7.992/8.468s, scaled 6.486/6.312/6.740, median 6.49.
- `tests/test_one_item_per_branch.py`: 3.376/3.322/3.627s, scaled 2.667/2.624/2.887, median 2.67.
- `tests/test_sync_credential.py`: 0.948/0.915/0.991s, scaled 0.749/0.723/0.789, median 0.75.
On 2026-12-30 (GRPH-3483) the 24 files with no entry, and the two sitting at the median
(`tests/test_tls_ca.py`, `tests/test_watcher_opt_in_on_approval.py`), were put on that same
scale. Three serial Postgres 16 passes of those 26 plus the 34 reference files in the
1.2-3.0 band nearest 1.88s (committed sum 63.35), 622 passed each pass. The references ran
at 0.7039x, 0.7478x and 0.7347x, so each pass was divided by its ratio and the median of the
three committed.
On 2026-12-31 (GRPH-3537) the 23 files with no entry, and two at the median
(`tests/test_password_reset.py`, `tests/test_rule_human_clause.py`), were put on that same
scale. Three serial Postgres 16 passes of those 25 plus 34 reference files in the
1.2-3.0 band nearest 1.88s (committed sum 63.51), 614 passed each pass. The references ran
at 1.2885x, 2.1591x and 1.4279x (the host was loaded), so each pass was divided by its ratio
and the median of the three committed.
On 2027-01-01 (GRPH-3742) the 25 files with no entry, and one at the median
(`tests/test_impact.py`), were put on that same scale. Three serial Postgres 16 passes of
those 26 plus 34 reference files in the 1.2-3.0 band nearest 1.88s (committed sum 63.62),
823 passed each pass. The references ran at 1.7958x, 1.7029x and 1.6839x, so each pass was
divided by its ratio and the median of the three committed. The entries make the table 880
long, so its median moves to 2.79 and the count is 1: `tests/test_open_item_loads.py`.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from statistics import median

ENV = "GRAPHBAN_TEST_SHARD"
_WEIGHTS = Path(__file__).with_name("shard_weights.json")


def parse(value: str | None) -> tuple[int, int] | None:
    """`"2/3"` → (2, 3). Unset/blank → None (run everything). Anything else is an error:
    a typo must not quietly run zero tests and report green."""
    if not value or not value.strip():
        return None
    try:
        k, n = (int(x) for x in value.strip().split("/"))
    except ValueError:
        raise ValueError(f"{ENV} must look like k/N, got {value!r}") from None
    if not (n >= 1 and 1 <= k <= n):
        raise ValueError(f"{ENV}={value!r}: need 1 <= k <= N")
    return k, n


#: Per-file weights that differ on SQLite by enough to unbalance its shards (GRPH-1968),
#: laid over `shard_weights.json` when the run's DATABASE_URL is SQLite. Only outliers belong
#: here: `tests/test_roster_bind_parameters.py` builds a roster past SQLite's 32,766-parameter
#: limit and measured 58.78s for one call on SQLite (`-n 4`, darwin, 2026-11-30) against its
#: 0.98 in the Postgres table — enough on its own to make SQLite shard 1/3 take 112-140s while
#: 2/3 and 3/3 took 60-64s. Every SQLite shard reads the same URL scheme, so every shard still
#: computes the same partition.
_SQLITE_WEIGHTS = Path(__file__).with_name("shard_weights_sqlite.json")


def _is_sqlite() -> bool:
    return os.environ.get("DATABASE_URL", "sqlite").startswith("sqlite")


def load_weights() -> dict[str, float]:
    weights = json.loads(_WEIGHTS.read_text())
    if _is_sqlite():
        weights.update(json.loads(_SQLITE_WEIGHTS.read_text()))
    return weights


def partition(files: list[str], n: int, weights: dict[str, float]) -> list[list[str]]:
    """`files` split into `n` lists covering each file exactly once."""
    default = median(weights.values()) if weights else 1.0
    order = sorted(set(files), key=lambda f: (-weights.get(f, default), f))
    shards: list[list[str]] = [[] for _ in range(n)]
    load = [0.0] * n
    for f in order:
        i = min(range(n), key=lambda j: (load[j], j))
        shards[i].append(f)
        load[i] += weights.get(f, default)
    return shards


def select(items, value: str | None):
    """Split by file, preserving every collected ID and its order within each side."""
    spec = parse(value)
    if spec is None:
        return list(items), []
    k, n = spec
    # Group only for the weight calculation. Each item (including every parameter
    # and both database and pure tests) must still be dispatched exactly once.
    collected = [(it.nodeid.split("::", 1)[0], it) for it in items]
    mine = set(partition([path for path, _ in collected], n, load_weights())[k - 1])
    kept, dropped = [], []
    for path, item in collected:
        (kept if path in mine else dropped).append(item)
    return kept, dropped


def env_value() -> str | None:
    return os.environ.get(ENV)


#: How many unweighted files main may carry before CI files a refresh (GRPH-2771).
#: "Passes 25" is this comparison: more than 25, the same line the old pytest used.
LIMIT = 25


def unweighted_split(files, weights) -> tuple[list[str], list[str], float | None]:
    """`(missing, at_median, median)` for `files` against `weights`.

    Unweighted is no entry, or an entry equal to the table median rounded the way the file
    stores it (GRPH-2630). The median of an odd table is one of its entries, so a measured
    file can sit in `at_median` too — callers say "possibly", not "guessed".
    """
    at = round(median(weights.values()), 2) if weights else None
    missing = [f for f in files if f not in weights]
    at_median = [
        f for f in files
        if f in weights and at is not None and round(float(weights[f]), 2) == at
    ]
    return missing, at_median, at


def pr_weight_verdict(base_files, head_files, base_weights, head_weights, *,
                      limit: int = LIMIT) -> dict:
    """How a pull request stands against the shard-weight table (GRPH-2771).

    New files are those on the head and not on the base, judged against the head table.
    Main's count is the base files against the base table. A pull request is not failed
    for either number: the count that used to fail CI is main's, and only the PR's own
    new unweighted files are named.

    `head_unweighted_count` is the old whole-tree count. Sabotage of the "does not fail"
    claim is the one assignment below: `failed = head_count > limit`.
    """
    base_set = set(base_files)
    new_files = [f for f in head_files if f not in base_set]
    new_missing, new_median, _at = unweighted_split(new_files, head_weights)
    base_missing, base_median, _base_at = unweighted_split(base_files, base_weights)
    head_missing, head_median, _head_at = unweighted_split(head_files, head_weights)
    main_count = len(base_missing) + len(base_median)
    head_count = len(head_missing) + len(head_median)
    failed = False
    return {
        "failed": failed,
        "new_unweighted": new_missing + new_median,
        "main_unweighted_count": main_count,
        "main_over_limit": main_count > limit,
        "head_unweighted_count": head_count,
    }


def weight_summary(verdict, *, item_key: str | None = None,
                   file_note: str | None = None) -> str:
    """The CI summary for `verdict`. Empty when there is nothing to say.

    A main that is over the limit with neither an item key nor a note must not read as
    "no refresh was needed": the sentence says no item was named.
    """
    parts: list[str] = []
    new = list(verdict.get("new_unweighted") or [])
    if new:
        named = ", ".join(new)
        parts.append(
            f"This pull request adds unweighted backend test file(s): {named}. "
            "The pull request is not failed for them. "
            "Measure them as REFRESHING in backend/tests/sharding.py describes."
        )
    if verdict.get("main_over_limit"):
        n = verdict.get("main_unweighted_count")
        if item_key:
            parts.append(
                f"Main has {n} unweighted backend test files (limit {LIMIT}). "
                f"Refresh item: {item_key}."
            )
        elif file_note:
            parts.append(f"The refresh item was not filed: {file_note}.")
        else:
            parts.append("No refresh item was named.")
    elif item_key:
        parts.append(f"Shard-weight refresh item {item_key} is open.")
    return "\n".join(parts)
