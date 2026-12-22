# Token economics, 2026-08-01 to 2026-08-31

> DESCRIPTIVE ONLY - no control arm, no counterfactual. These figures say where tokens went in the window, not what would have happened otherwise. Tokens, not prices: no rate card is applied.

- environment: default
- transcripts read: 4; with a turn in the window: 3
- malformed lines skipped: 1; assistant records without a timestamp skipped: 1

## Totals by class

| class | tokens | share of all tokens |
|---|---:|---:|
| output | 77 | 77/522 (14.8%) |
| of which thinking | 3 | 3/522 (0.6%) |
| uncached input (input + cache creation) | 345 | 345/522 (66.1%) |
| - input | 165 | 165/522 (31.6%) |
| - cache creation | 180 | 180/522 (34.5%) |
| cache read | 100 | 100/522 (19.2%) |

Turns: 5. Transcripts: 3.

Turns lacking a field (absent, not counted as zero): input_tokens 0/5 (0.0%); cache_creation_input_tokens 3/5 (60.0%); cache_read_input_tokens 3/5 (60.0%); output_tokens 0/5 (0.0%); thinking_tokens 4/5 (80.0%); ttl_breakdown 4/5 (80.0%).

## Main session and sidechain

| side | transcripts | turns | output | uncached input | cache read |
|---|---:|---:|---:|---:|---:|
| main | 2/3 (66.7%) | 4/5 (80.0%) | 72 | 325 | 100 |
| sidechain | 1/3 (33.3%) | 1/5 (20.0%) | 5 | 20 | 0 |

## By model

Attributed per message, not per file.

| model | turns | output | output share | uncached input | cache read |
|---|---:|---:|---:|---:|---:|
| model-a | 3/5 (60.0%) | 62 | 62/77 (80.5%) | 170 | 100 |
| model-b | 2/5 (40.0%) | 15 | 15/77 (19.5%) | 175 | 0 |

## Cache creation by time to live

| time to live | tokens | share of cache creation |
|---|---:|---:|
| 5 minutes | 40 | 40/180 (22.2%) |
| 1 hour | 0 | 0/180 (0.0%) |
| unattributed (no breakdown) | 140 | 140/180 (77.8%) |

Turns that created cache without a breakdown: 1/2 (50.0%).

## Cache re-creation

- events: 1/2 (50.0%) of the turns k >= 2
- tokens re-created: 140, 140/345 (40.6%) of uncached input
- gap to the previous turn: median 1,140.0 s, max 1,140.0 s
- events after a gap over 300 s: 1/1 (100.0%)

## Per transcript

| figure | n | median | mean | total |
|---|---:|---:|---:|---:|
| T (turns) | 3 | 1.0 | 1.7 | 5 |
| C0 (cold start) | 3 | 30.0 | 50.0 | - |
| Cf (final context) | 3 | 30.0 | 65.0 | - |
| g (growth per turn, T >= 2) | 1/3 (33.3%) | 22.5 | 22.5 | - |

Largest 3 by final context:

| session | agent | T | C0 | Cf | g | re-creation events |
|---|---|---:|---:|---:|---:|---:|
| s1 | (main) | 3 | 100 | 145 | 22.5 | 1 |
| s2 | (main) | 1 | 30 | 30 | n/a | 0 |
| s1 | agent-a | 1 | 20 | 20 | n/a | 0 |

## Definitions

- A turn is one assistant message, deduplicated by `message.id` within a transcript: the largest value of each field, the earliest timestamp, the message's own model.
- context(k) = input + cache_creation + cache_read of turn k (the fields present).
- Per transcript: T = turns; C0 = context(1); Cf = context(T); g = (Cf - C0) / (T - 1) when T >= 2.
- Uncached input = input + cache_creation.
- A cache re-creation event is a turn k >= 2 whose cache_creation exceeds 0.5 x context(k - 1); its gap is the seconds since turn k - 1.
- The window is inclusive, by the UTC date of a turn's earliest timestamp.
