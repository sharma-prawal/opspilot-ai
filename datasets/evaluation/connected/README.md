# Connected and uploaded incident benchmark: frozen inputs

Synthetic data only. Written by `scripts/capture_connected_benchmark.py` (`make benchmark-capture`); read by
`opspilot-eval connected` (`make benchmark-connected`). Method and metrics: `docs/evaluation/CONNECTED.md`.

- `manifest.json`: each scenario's incident request (as the API would receive it) and the SHA-256 of each input.
  The benchmark refuses to run when a file does not match.
- `snapshots/<scenario>.json`: the normalized snapshot (`dataset` + per-query `queries` provenance) collected by
  OpsPilot's real connectors from the synthetic fixtures, one record per line.
- `uploads/<scenario>/`: copies of the synthetic example files from `apps/web/public/examples/uploads/`.

Answer keys are not here: they are in `datasets/evaluation/ground_truth/connected/`. Do not edit these files by
hand; re-run the capture and review the diff.
