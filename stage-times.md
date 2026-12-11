# stage-report (stage log): pkg

Wall 173.7 s, sum of stage spans 379.5 s, saved by parallel groups 205.8 s. Tokens in/out/cache_read/cache_write: 127,802 / 53,992 / 52,498 / 21,220.

| stage | compare id | start | end | wall s | attempts | status | model | in | out | cache read | cache write | token_source | null reason |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| pre_review_gate | pre_review_gate | 2026-12-11T18:53:42Z | 2026-12-11T18:55:43Z | 121.0 | 2 | ok | null | null | null | null | null | stage_log | stage ran no model call |
| rubric_before | rubric_before | 2026-12-11T18:53:42Z | 2026-12-11T18:54:25Z | 42.6 | 1 | ok | deepseek-flash | 25,616 | 11,820 | 12,800 | 0 | stage_log |  |
| feedback | feedback | 2026-12-11T18:53:42Z | 2026-12-11T18:54:34Z | 52.2 | 1 | ok | gemini-4-hydrogen | 25,360 | 12,035 | 0 | 0 | stage_log |  |
| revise | revise_v2 | 2026-12-11T18:54:34Z | 2026-12-11T18:55:23Z | 48.8 | 1 | ok | sonnet | 2 | 8,418 | 649 | 9,619 | stage_log |  |
| links_retained | links_retained | 2026-12-11T18:55:23Z | 2026-12-11T18:55:43Z | 19.8 | 2 | ok | null | null | null | null | null | stage_log | stage ran no model call |
| link_fix | link_fix | 2026-12-11T18:55:23Z | 2026-12-11T18:55:43Z | 19.8 | 1 | ok | sonnet | 2 | 4,357 | 649 | 11,601 | stage_log |  |
| pairwise_ba | pairwise_ba | 2026-12-11T18:55:43Z | 2026-12-11T18:55:54Z | 11.1 | 1 | ok | deepseek-flash | 25,675 | 993 | 12,800 | 0 | stage_log |  |
| pairwise_ab | pairwise_ab | 2026-12-11T18:55:43Z | 2026-12-11T18:55:54Z | 11.6 | 1 | ok | deepseek-flash | 25,674 | 1,134 | 12,800 | 0 | stage_log |  |
| judge | review_v1 | 2026-12-11T18:55:43Z | 2026-12-11T18:56:36Z | 52.6 | 1 | ok | deepseek-flash | 25,473 | 15,235 | 12,800 | 0 | stage_log |  |
| judge_round | judge_round | 2026-12-11T18:56:36Z | 2026-12-11T18:56:36Z | 0.0 | 1 | ok | null | null | null | null | null | stage_log | stage ran no model call |

## Feedback rounds

| round | minutes | in tokens | out tokens | metered cost usd | feedback (family) | independent | judge (route) | rubric before | rubric after | delta | pairwise | blocked |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 2.892 | 127,802 | 53,992 | 0.153651 | hermes_gemini (gemini) | no | hermes_deepseek (fallback) | 8.684 | 9.211 | 0.527 | v1_wins | no |
