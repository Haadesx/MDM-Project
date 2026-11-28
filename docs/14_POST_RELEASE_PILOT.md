# Post-release Timestral pilot

[Submission PDF with the pilot as Appendix C](../output/pdf/cooperalink-submission-with-post-release-pilot.pdf)

The first post-release window targets October 16 through November 14, 2026, inclusive in UTC. The frozen checkpoint was publicly available on October 15. The pilot uses the same 30 countries, 435 country pairs, predictions from ten models, and frozen fitted heads from the accepted 2020–2024 study. Forecasts use only the 119-day certified history ending October 15. [Mistral release](https://mistral.ai/news/timestral/) · [Pinned Timestral-209M revision](https://huggingface.co/mistralai/Timestral-209M/tree/9874d252ab0aae16f7f7c999f98f98d6ad7d8365)

Forecasts were generated on November 28, after the first window closed. The runner saved 4,350 predictions, then joined the separately certified target records. This makes the first window a retrospective post-release pilot. It scored every candidate pair. Of these, 258 were positive and 253 were active in the previous 30 days.

## Results

| Model | Average precision | ROC-AUC |
| --- | ---: | ---: |
| ARIMA | 0.8747 | 0.8028 |
| Static topology logistic | 0.8436 | 0.7620 |
| Prophet | 0.8357 | 0.7430 |
| Preferential attachment | 0.8207 | 0.7431 |
| Recent 30-day count | 0.8201 | 0.7499 |
| Common neighbors | 0.8130 | 0.7429 |
| Timestral-209M, count only | 0.7787 | 0.6919 |
| Jaccard | 0.7725 | 0.6915 |
| Timestral-209M, count plus graph | 0.7597 | 0.6521 |
| Binary persistence | 0.7024 | 0.6807 |

ARIMA led on both metrics. Graph-enhanced Timestral gained 5.73 percentage points of average precision over binary persistence and trailed count-only Timestral by 1.91 points. Its ROC-AUC was 2.86 points below binary persistence. Treat these as descriptive results from one window.

[Metric summary](../outputs/mdm-post-pilot-20261015/metrics_summary.csv) · [Paired comparisons](../outputs/mdm-post-pilot-20261015/paired_comparisons.csv) · [Prediction receipt](../outputs/mdm-post-pilot-20261015/forecast_receipt.json) · [Evaluation receipt](../outputs/mdm-post-pilot-20261015/post_release_evaluation.json)

## Reproduce the first window

The BigQuery Sandbox project had no linked billing account. The completed query selected all exact CAMEO `061` records in the required interval by UTC `DATEADDED`. Its local export contains 138,083 rows across 149 days. The certification script checks the result count and file hash, then writes separate source manifests for 110,606 history rows and 27,477 label rows. [GDELT data documentation](https://www.gdeltproject.org/data.html) · [Completed query receipt](../data/post_release_pilot/job_receipt.json)

From the repository root, prepare the locked Python environment and cache the pinned checkpoint. [Model and hardware prerequisites](10_RUNBOOK.md#model-and-hardware-prerequisites)

```bash
uv sync --locked --python 3.12 --extra test
pilot_work=$(mktemp -d)
pilot_input="$pilot_work/inputs"
pilot_run="$pilot_work/mdm-post-pilot-20261015"
uv run --no-sync python scripts/certify_post_release_export.py \
  --csv data/post_release_pilot/gdelt-061-20260619-20261114.csv \
  --receipt data/post_release_pilot/job_receipt.json --output "$pilot_input"
uv run --no-sync python scripts/run_post_release_pilot.py forecast \
  --input "$pilot_input/history" --origin 2026-10-15 --output "$pilot_run"
uv run --no-sync python scripts/run_post_release_pilot.py evaluate \
  --input "$pilot_input/labels" --origin 2026-10-15 --output "$pilot_run"
```

## Next window

The next cutoff is November 14, with target dates November 15 through December 14 UTC. On November 28 the runner saved 4,350 forecasts across all ten models using the certified history ending November 14. The initial export ended on the cutoff, so the forecast had access to history only. It was generated mid-window. The evaluation awaits certified target data. [Second-window forecast receipt](../outputs/mdm-post-pilot-20261114/forecast_receipt.json)

To rebuild that forecast, add `--history-origin 2026-11-14` to the certification command and use a fresh input directory. Then run `forecast --origin 2026-11-14` with that directory's `history` input and a fresh output directory.

Once December 14 UTC has ended and source coverage is complete, repeat the query in the receipt with UTC `DATEADDED` bounds `20260719000000` and `20261215000000`. Record the new completed job ID, UTC timestamp, result count, and downloaded CSV hash in a new receipt with origin `2026-11-14`. Run the certification command with that receipt and use its `labels` directory with `evaluate --origin 2026-11-14`, pointing to the existing second-window forecast directory.

At this cadence, the twelfth target window ends October 10, 2027 UTC. For future prospective windows, freeze each forecast just after its cutoff once certified history is available, while keeping the target records separate. Preserve the actual forecast timestamp and report paired results once more windows mature.
