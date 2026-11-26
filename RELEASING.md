# Branching, releases and Zenodo DOIs

This applies to both repositories:

| Repository | Zenodo record (version 1) | Holds |
|---|---|---|
| `FinCube-23/DAO-Proposal-Governance` | 10.5281/zenodo.18376279 | System code (services, DORI module, contracts) |
| `FinCube-23/performance-testing` | 10.5281/zenodo.18339180 | k6 scripts, experiment harness, run data, analysis |

Each Zenodo record has a **concept DOI** (all versions) and a **version DOI** per release.
The paper cites **version DOIs**, so readers get exactly the code and data behind each number.

## 1. Versions

- `v1.0.0`: the state archived for the original submission (Sepolia baseline). If that commit is not tagged yet,
  find the commit whose content matches the version 1 Zenodo zip and tag it: `git tag -a v1.0.0 <commit> -m "Sepolia baseline (submitted manuscript)"`.
- `v2.0.0-rc.N`: release candidates on the experiment branch. Paper experiments run from these tags.
- `v2.0.0`: the squash commit on `main`, cited in the revised manuscript.

## 2. Branches

Both repositories use the same branch names, so a run manifest points to matching code in each.

| Branch | Purpose |
|---|---|
| `main` | Released states only. Receives one squash merge per release. |
| `experiment/dori-v2-eval` | Integration branch for the DORI v2 evaluation. All work for the revision lands here. |
| `dori-v2-eval/<type>-<topic>` | Short-lived sub-branches, created from and merged back into `experiment/dori-v2-eval`. |

Git cannot hold both `experiment/dori-v2-eval` and `experiment/dori-v2-eval/<x>`, because a branch name cannot
also be a folder of other branches. Sub-branches therefore use the `dori-v2-eval/` prefix.

Sub-branch names (`<type>` matches the commit types below):

| Repository | Sub-branches |
|---|---|
| DAO-Proposal-Governance | `dori-v2-eval/feat-eventkey`, `dori-v2-eval/feat-reconcile-q2`, `dori-v2-eval/feat-sources`, `dori-v2-eval/feat-consumer-receipts`, `dori-v2-eval/feat-multilog-contract` |
| performance-testing | `dori-v2-eval/feat-replay-harness`, `dori-v2-eval/exp-t1-missed-notification`, `dori-v2-eval/exp-t2-source-disagreement`, `dori-v2-eval/exp-t3-delivery`, `dori-v2-eval/exp-t4-multilog`, `dori-v2-eval/analysis-revision` |

Workflow:

```sh
# once, in each repository (FinCube: branch from the branch the experiments build on; check `git log main..dev`)
git switch main && git pull
git switch -c experiment/dori-v2-eval && git push -u origin experiment/dori-v2-eval

# per topic
git switch experiment/dori-v2-eval && git pull
git switch -c dori-v2-eval/feat-eventkey
# ... commits ...
git push -u origin dori-v2-eval/feat-eventkey      # open a PR into experiment/dori-v2-eval
```

Merging:

- Sub-branch → `experiment/dori-v2-eval`: pull request, **squash merge**, delete the sub-branch.
  The PR title becomes the commit message, so it follows the convention below.
- `experiment/dori-v2-eval` → `main`: one **squash merge** after the final experiments, then tag `v2.0.0` on that commit.
- **Do not delete `experiment/dori-v2-eval`** after the squash, and keep every `v2.0.0-rc.N` tag. Run manifests record
  commits from this branch; the squash commit on `main` has a different hash, and unreferenced commits can disappear.

Before tagging `v2.0.0`, confirm that `main` holds exactly the code the final runs used:

```sh
git diff --stat v2.0.0-rc.N main     # must print nothing
```

## 3. Commit messages

```
<type>(<scope>): <summary in imperative mood, max 72 characters>

<optional body: what and why>

Refs: <reviewer comment IDs>
```

| Type | Use for |
|---|---|
| `feat` | New behaviour (EventKey, reconciliation, consumers, harness) |
| `fix` | Bug fix |
| `exp` | Experiment definitions and configurations (fault plans, seeds, run scripts) |
| `analysis` | Analysis code, tables, figures |
| `test` | Unit or integration tests |
| `docs` | README, RELEASING, comments |
| `refactor` | Restructuring without behaviour change |
| `chore` | Dependencies, metadata, release files |

Scopes: `eventkey`, `reconcile`, `sources`, `consumers`, `migrations`, `contracts`, `config` (FinCube);
`harness`, `replay`, `injector`, `telemetry`, `t1`, `t2`, `t3`, `t4`, `analysis`, `release` (performance-testing).

`Refs:` uses the review comment IDs from the response letter: `ED-1` to `ED-4` (Academic Editor),
`R1-1`... (Reviewer 1), `R2-1`... (Reviewer 2). This lets the response letter point to exact commits.

Examples:

```
feat(eventkey): derive EventKey from chainId, contract, txHash and logIndex
exp(t1): add gap plans of 5% and 10% with seeds 1001-1010
fix(consumers): nack and requeue on processing error instead of acking
analysis(t2): report false admissions for q=1 and q=2 with 95% CI
```

The squash commit on `main`:

```
feat(dori): DORI v2 evaluation for the Future Internet revision

EventKey, two-source reconciliation with canonical lookup, consumer receipts,
replay and fault-injection harness, repeated runs.

Refs: ED-1, ED-2, ED-3, R1-3, R1-5, R2-1
```

Enable the commit-message check once per clone: `git config core.hooksPath .githooks`.

## 3a. Rule for numbers in the paper

A number may appear in the paper only if it comes from a run whose `manifest.json` shows:

- `allow_dirty: false`, and
- commits for both repositories that are reachable from a `v2.0.0-rc.N` tag.

`scripts/run_experiment.sh` refuses to start with uncommitted changes unless `ALLOW_DIRTY=1` (trial runs only).
If a fix lands after an experiment batch, tag a new `rc`, rerun the affected experiments, and keep the earlier
run folders out of the paper.

## 4. Release checklist

1. **Rotate exposed keys.** A real Alchemy key was committed in `rpc-tests/alchemy-test.js` and is inside the version 1 archive, which cannot be changed. Revoke it in the Alchemy dashboard; revoking is the fix, rewriting git history is not needed.
2. Fill every `TODO` in `.zenodo.json` and `CITATION.cff` (affiliations, licence, DOIs, date) and set the `CHANGELOG.md` date.
   Creators should match the version 1 record unless authorship changed; check with all authors.
3. Add a `LICENSE` to `performance-testing` (none exists yet). FinCube already uses MIT.
4. `scripts/check_release.sh v2.0.0` must pass in each repository.
5. `scripts/bundle_results.sh v2.0.0` (performance-testing) verifies all run checksums and builds `dist/results-v2.0.0.tar.gz`.
6. Squash-merge `experiment/dori-v2-eval` into `main`, check `git diff --stat v2.0.0-rc.N main` is empty, then
   `git tag -a v2.0.0 -m "DORI v2 evaluation release" && git push origin main v2.0.0`.
7. Create the GitHub release from the tag; paste the changelog section.
8. Create the Zenodo version (section 5), publish, then download it once and check the checksums.
9. Put the version DOIs into the manuscript (Data Availability), the response letter and `CITATION.cff`.

## 5. Zenodo: new version under the same concept DOI

First check how each version 1 record was created. On the record page, a GitHub-created record links to the
GitHub release and was published automatically. A manual upload shows files you uploaded yourself.

**If the record was a manual upload** (recommended path, and required for the data bundle):

1. Open the version 1 record, click **New version**. Zenodo links it to the same concept DOI.
2. In the draft, reserve the DOI (**Get a DOI now**) and write it into `CITATION.cff`, the manuscript and the response letter.
3. Remove the old files; upload the GitHub release zip of the tag and, for performance-testing, `results-v2.0.0.tar.gz` with its `.sha256`.
4. Update version (`2.0.0`), publication date, description (what changed) and related identifiers:
   the other repository's version DOI (`references`) and, once known, the article DOI (`is supplement to`).
5. Publish. Do this before submitting the revision, so reviewers can open the DOI.

Do **not** switch on the Zenodo–GitHub integration for a repository whose version 1 was a manual upload: it creates
a separate record with a new concept DOI instead of a new version of the existing one.

**If the record was created by the GitHub integration:** publishing the GitHub release creates the new version
automatically, using `.zenodo.json` for metadata. The archive then holds the source zip only, so put the run
data into the performance-testing record through the manual path above.

## 6. Citing in the paper

- Original Sepolia results: the version 1 DOIs.
- Revision experiments and re-analysis: the `v2.0.0` version DOIs of both repositories.
- Optionally mention the concept DOIs for "latest version".
