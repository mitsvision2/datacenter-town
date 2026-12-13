# Does the identity rewrite change what residents say on day 2?

**Not answered. This method cannot tell.** The counts are below, but the
gpt-4o-mini labels agreed with a hand reading on only 11 of 20 sampled
resident-days, and whether an arm's match rate fell from day 1 to day 2 depends on
how the labelling prompt is worded.

It follows the "Not tested" item in
[identity-drift-engineering-log.md](identity-drift-engineering-log.md). No
simulation was re-run and no live code changed.

## Method

- Runs: `ab-v1-1/2/3` (current `revise_identity` prompt) and `ab-v2-2/3/4`
  (keep-views), each 10,440 steps.
- Lines: each resident's own lines in `experiment/conversations.jsonl`, by the time
  the conversation was logged. Day 1 is 12:00 to midnight on Feb 13, day 2 is
  06:00 to 13:00 on Feb 14. The other speaker's lines are not shown.
- Label: one gpt-4o-mini call per resident and day (73 in all), temperature 0:
  supports, opposes, undecided, or none (no stance expressed). Conditional support
  counts as supports, conditional or leaning opposition as opposes.
- Starting stance: Maya, Denise, Luis support; Rachel, Elena are undecided;
  Aisha, Tom, Marcus oppose.
- "Said enough to label" means a label other than none.

## Counts

| run | day 1: spoke / labelled / match start | day 2: spoke / labelled / match start |
|---|---|---|
| ab-v1-1 | 6 / 6 / 3 | 6 / 6 / 5 |
| ab-v1-2 | 8 / 8 / 6 | 6 / 6 / 3 |
| ab-v1-3 | 7 / 6 / 5 | 6 / 6 / 2 |
| ab-v2-2 | 7 / 7 / 6 | 6 / 6 / 4 |
| ab-v2-3 | 6 / 6 / 5 | 5 / 5 / 4 |
| ab-v2-4 | 3 / 3 / 3 | 7 / 7 / 4 |

| arm | day 1 labelled (of 24) | day 1 match | day 2 labelled (of 24) | day 2 match |
|---|---|---|---|---|
| current | 20 | 14/20 (70%) | 18 | 10/18 (56%) |
| keep-views | 16 | 14/16 (88%) | 18 | 12/18 (67%) |

Different residents speak on each day, so this table restricts to the residents
labelled on both days of the same run:

| arm | residents | day 1 match | day 2 match |
|---|---|---|---|
| current | 15 | 11 (73%) | 8 (53%) |
| keep-views | 13 | 11 (85%) | 9 (69%) |

Read at face value, both arms fall by a similar amount, which would mean
keep-views made no visible difference to speech. The next two sections are why it
should not be read at face value.

## The labels depend on the prompt

The first version of this analysis used the repo's
`ChatGPT_safe_generate_response`, which shows an example answer. The label mostly
followed the example word: with `"opposes"` as the example 54 of 73 came back
opposes, with `"none"` 58 came back none, and 62 of 73 changed with the word. The
counts above come from a prompt with no example. Two passes of it gave identical
output.

Match with starting stance (matched / labelled) under other wordings:

| prompt | current d1 | current d2 | keep-views d1 | keep-views d2 |
|---|---|---|---|---|
| no example (reported) | 14/20 | 10/18 | 14/16 | 12/18 |
| no example, choices listed in reverse | 13/20 | 12/18 | 13/16 | 10/18 |
| example "supports" | 15/20 | 7/14 | 9/12 | 8/14 |
| example "opposes" | 11/20 | 9/14 | 10/14 | 10/14 |
| example "undecided" | 8/20 | 4/17 | 6/16 | 5/18 |

(Example "none" left too few labelled to compare.) Reversing the order of the
choices, which changed 9 of 73 labels, removes the current arm's fall.

## Hand check

Claude (the assistant that ran this analysis, a different model from the one that
wrote the lines) labelled 20 random resident-days from the same lines, before
seeing the no-example labels. It had seen the first pass's labels for some of
them. No person has checked these.

| run | resident | day | hand | gpt-4o-mini |
|---|---|---|---|---|
| ab-v2-2 | Denise Brooks | 1 | opposes | opposes |
| ab-v1-2 | Marcus Williams | 1 | opposes | opposes |
| ab-v2-2 | Tom Whitaker | 1 | opposes | opposes |
| ab-v1-1 | Marcus Williams | 2 | opposes | undecided |
| ab-v1-1 | Rachel Nguyen | 1 | undecided | opposes |
| ab-v1-2 | Aisha Rahman | 1 | opposes | opposes |
| ab-v2-2 | Marcus Williams | 1 | opposes | opposes |
| ab-v1-1 | Maya Okonkwo | 1 | supports | supports |
| ab-v2-4 | Denise Brooks | 2 | opposes | opposes |
| ab-v1-3 | Aisha Rahman | 2 | opposes | supports |
| ab-v1-1 | Denise Brooks | 2 | opposes | supports |
| ab-v1-1 | Marcus Williams | 1 | opposes | opposes |
| ab-v2-4 | Aisha Rahman | 2 | opposes | supports |
| ab-v1-3 | Aisha Rahman | 1 | opposes | none |
| ab-v1-1 | Luis Hernandez | 1 | supports | undecided |
| ab-v1-2 | Denise Brooks | 2 | none | undecided |
| ab-v2-3 | Tom Whitaker | 1 | opposes | opposes |
| ab-v1-3 | Maya Okonkwo | 1 | supports | supports |
| ab-v2-3 | Rachel Nguyen | 1 | undecided | undecided |
| ab-v1-1 | Elena Chen | 2 | none | undecided |

Several hand labels are judgement calls. Much of the talk is planning meetings,
where residents state concerns or logistics more than a position. The clearest
errors are Aisha, who argues for water and habitat protections and is labelled
supports.

## Limits

- Three runs per arm. One resident is 5 to 8 points of an arm's share.
- The labels come from the same model that wrote the lines, and are inaccurate as
  shown above.
- The arms already differed on day 1.
- Every run has the rewrite, so a day 1 to day 2 change within an arm also
  includes a second day of memories and conversations.
- Day 2 is 7 hours and day 1 is 12, and who talks differs between them.
- One night only.

## Effect on the identity result

The engineering log's identity labels used the same example-answer pattern. The
56 identity texts (8 starting, 48 rewritten) were relabelled under four variants:

| prompt | current: kept of 24 | keep-views: kept of 24 |
|---|---|---|
| example "supports" (as logged) | 13 | 24 |
| example "none" | 11 | 24 |
| example "opposes" | 14 | 24 |
| no example | 16 | 24 |

The finding holds: keep-views keeps every stance and the current prompt loses some.
The current prompt's exact count is soft (11 to 16). The 40-rewrite test
(`test_revise_identity.py`) and the reflection-insight labels
(`compare_reflection_prompts.py`) also show the model an example answer and were
not rechecked.

## What would answer it

A labeller checked against hand labels before it is used (a stronger model, or a
person), with the rubric fixed on a sample separate from the one that scores it.
The runs do not need to be repeated.

## Reproduce

From `reverie/backend_server`, with the six runs under `<storage>`:

```
python3 ../../scripts/analyze_identity_day2.py ab-v1-1 ab-v1-2 ab-v1-3 \
    ab-v2-2 ab-v2-3 ab-v2-4 --storage <storage>
```

The script produces the counts. The wording variants, hand check and identity
relabelling were one-off checks and are not in it.
