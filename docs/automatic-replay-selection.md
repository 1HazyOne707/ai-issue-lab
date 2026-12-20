# Watcher-driven replay selection

A CI incident now contains a `replay_plan`. For a verified unittest failure with one failed job, the watcher reads the original exception signatures, finds a later successful run of the same workflow, branch and event, checks descendant history and verifies both logged checkout trees against their head trees. It selects changed Python files and exact failed test identities. If no qualifying later run exists, pending incidents are revisited on subsequent scans within the existing 90-day state retention. The plan is evidence for an experiment, not a causal diagnosis.

The watcher does not execute monitored repository code. To run a trusted experiment, use the two explicit commands in separate disposable environments:

```sh
python -m scripts.replay_planning --repository OWNER/REPO --run-id RUN_ID \
  --output plan.json --snapshot-dir snapshots
python -m scripts.execute_replay_plan --trusted-runner --plan plan.json \
  --snapshots snapshots --output diagnosis.json
```

The selection command needs an Actions/contents read token; the experiment should not have that token. Selected bytes are verified against Git blob IDs when staged and again before execution. For test-only changes, both checkout trees must establish that all other tracked regular files are identical and within the snapshot budget. Those unchanged files are staged as context, including fixture data. Ordinary replay must reproduce the exact exception; if it does not, a retry may use the uniquely recorded historical exception timestamp as the Python datetime clock for every counterfactual. The report retains both the ordinary failure baseline and the clock used.

When a failing exception explicitly reports a missing Python module and a later verified green job both adds the matching requirements declaration and executes a newly added installation step in the same workflow, the planner emits `dependency_failure_supported` with the observed module, workflow, requirements file, and successful installation evidence. This is corroborated historical diagnosis, not an isolated causal experiment. The watcher never executes the workflow or installs dependencies.

The validation workflow selects four real historical CI runs by run ID only (48684049196, 49360494591, 48681611844, 48674514070). Expected outcomes are checked after selection and replay.

Current boundaries: unittest only; one failed job; same-branch descendant repair; modified Python files or a narrowly corroborated missing-dependency workflow repair; a maximum of 200 tracked regular files and 10 MiB per test-only snapshot; bounded successful-run history. Ambiguous or incomplete evidence abstains. This does not execute every newly failing repository automatically, discover a repair when no later success exists, or produce a patch. No external models or agents.
