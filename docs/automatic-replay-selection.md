# Watcher-driven replay selection

A CI incident now contains a `replay_plan`. For a verified unittest failure with one failed job, the watcher reads the original exception signatures, finds a later successful run of the same workflow, branch and event, checks descendant history and verifies both logged checkout trees against their head trees. It selects changed Python files and exact failed test identities. If no qualifying later run exists, pending incidents are revisited on subsequent scans within the existing 90-day state retention. The plan is evidence for an experiment, not a causal diagnosis.

The watcher does not execute monitored repository code. To run a trusted experiment, use the two explicit commands in separate disposable environments:

```sh
python -m scripts.replay_planning --repository OWNER/REPO --run-id RUN_ID \
  --output plan.json --snapshot-dir snapshots
python -m scripts.execute_replay_plan --trusted-runner --plan plan.json \
  --snapshots snapshots --output diagnosis.json
```

The selection command needs an Actions/contents read token; the experiment should not have that token. Selected bytes are verified against Git blob IDs when staged and again before execution. The historical validation workflow exercises these steps with only the real failed run ID 48684049196 as the input. Expected outcomes are asserted *after* the experiment.

Current boundaries: unittest only; one failed job; same-branch descendant repair; modified Python files only; no dependency-closure discovery; bounded successful-run history. Ambiguous or incomplete evidence abstains. This does not execute every newly failing repository automatically, discover a repair when no later success exists, or produce a patch. No external models or agents.
