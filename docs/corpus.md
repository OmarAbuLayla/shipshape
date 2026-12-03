# Evaluating the checks

Shipshape's checks are judged like a classifier. For every check we count:

- **Precision**: of the locations it reported, how many were real issues.
- **Recall**: of the issues we know about, how many it found.

## Public fixture corpus

`engine/corpus/fixtures/` contains small projects with deliberately planted issues. Each has an `expected.yaml`:

```yaml
expected:
  - {check: repro.hardcoded-path, path: train.py, line: 7}   # line matches within +-1
  - {check: repro.missing-seed, path: analysis.ipynb, cell: 3, line: 1}
  - {check: testing.no-tests, path: "."}                     # "." = whole project
```

`clean_project` expects nothing, so any finding there is a false positive. The test suite runs the corpus and fails on any miss or false positive.

## Private real-project corpus

Real projects can't live in the repository, so they're listed in a manifest inside `local/` (git-ignored):

```yaml
# local/real_corpus.yaml
projects:
  - name: writing-humanizer
    root: C:/path/to/Writing Humanizer
    expected:
      - {check: correctness.grouped-split-leakage, path: main.py, line: 128}
```

```bash
shipshape eval --manifest local/real_corpus.yaml
shipshape eval engine/corpus/fixtures --manifest local/real_corpus.yaml   # both
```

When you add a check, add a fixture that triggers it and make sure the clean project stays clean.

## Larger corpus of pinned projects

For measuring checks on code they have never seen, `shipshape corpus` works on a manifest of real projects, each pinned to a commit (kept in `local/`, never committed):

```yaml
# local/corpus/manifest.yaml
cache: ../../../corpus-cache          # where clones go, outside the repository
projects:
  - name: some-project
    url: https://github.com/owner/some-project
    commit: 0123456789abcdef0123456789abcdef01234567   # full hash
    category: paper                   # paper | kaggle | student | ai | clean
    licence: MIT
    paths: [src]                      # optional: only these folders (plus top-level files)
```

```bash
shipshape corpus fetch                 # every project at its pinned commit
shipshape corpus fetch --only some-project
```

Only code and config files are checked out, so data files in a repository are never downloaded. Nothing in the fetched code is run: git hooks, LFS downloads and symlinks are off, and a folder that is not Shipshape's own clone is never overwritten.

```bash
shipshape corpus scan                  # no AI; reports and summary.json in results/<engine version>/
shipshape corpus scan --label before   # name the run yourself
shipshape corpus diff before after     # which checks and grades changed
```

The scan prints, per check, how many projects it fires in and how many places, split by category, then grades per category and the checks worth a look before labelling: ones that fire almost everywhere, ones that never fire, and ones that fire in a clean control. Since only code and config files are fetched, `security.env-file-not-ignored` cannot fire on the corpus.

### Labelling and precision

Counting findings says nothing about whether they are right, so a person labels a sample:

```bash
shipshape corpus sample                          # up to 10 places per check, at most 2 per project
shipshape corpus sample --more lint.star-import  # 30 more places for a borderline check
shipshape corpus report                          # precision per check so far
```

The sample is drawn once, with a fixed seed, from the latest scan and kept as `sample.json` next to the manifest. Each place is labelled real problem (`y`), false alarm (`n`), intended by the author (`i`) or can't tell (`?`); labels go to `labels.yaml`, keyed by project, check and stable location id, so they stay attached to the right place when the engine changes.

The report shows precision (real out of real plus false alarms) with a Wilson 95% interval, which stays honest with only ten labels: ten out of ten still means "at least about 72%". Verdicts: *keep* (interval starts at 70% or higher), *look at* (the interval straddles 80%: label more), *fix* (clearly below 80%), *drop* (below 50% even at best) and *more labels*. ", ask" is added when many places were intended, meaning the finding should read as a question.

### Bug mining

Precision says how often a finding is right, not how many real bugs Shipshape misses. Commit history helps there: a developer who wrote "fix data leakage" or "set the random seed" has said where a real bug was.

```bash
shipshape corpus mine                  # candidates in mining/candidates.json next to the manifest
shipshape corpus mine --depth 500      # look through fewer commits per project
shipshape corpus mine --github         # also GitHub's public commit search (needs gh)
```

`mine` fetches each project's history up to its pinned commit (commits and trees only, no file contents, nothing run) and keeps commits that change Python code or notebooks and whose message names a topic: leakage, split, seed, eval-mode, zero-grad, test-set, preprocessing or shuffle. Each topic lists the checks meant to catch it; preprocessing and shuffle have none yet, so every real fix of those is a miss and an idea for a rule. Obvious noise is filtered out (memory leaks, string splits, colour normalising), but commit messages stay noisy, so each candidate is judged before it counts. Clean controls are skipped unless `--include-clean` is given, since their fixes are about a library, not an analysis.

The corpus projects' own histories are short (about 1,350 commits across 36 projects), so `--github` adds commits from GitHub's commit search with phrases such as "fix data leakage" or "split by patient". Only public, non-fork Python or notebook repositories count, at most two commits from each, and only commits that modify code. Their changed files come from the API, so nothing is cloned at this step, and authors' names and emails are not kept. Topics are matched in a commit's subject and first paragraph only, since long messages mention leakage or seeds in passing.

```bash
shipshape corpus mine-scan                  # scan before and after each selected fix
shipshape corpus mine-scan --per-topic 20   # draw more GitHub fixes per topic
shipshape corpus mine-report                # caught, missed, still flagged, per topic
```

`mine-scan` takes every corpus candidate plus a seeded draw of GitHub ones, up to ten per topic and one per repository. Each fix and the commit before it are fetched into `_mined/` in the corpus cache (code and config files only, nothing run) and scanned. Only the places of the topic's checks in the files the fix changed, or about the whole project, count. If any were flagged before and fewer after, the fix was **caught**. If nothing was flagged before, the bug was **missed**. If as many places are flagged after as before, the case is **still flagged**, and a person has to look. Topics with no check yet are **no rule** and are not scanned. Cases are written to `mining/cases.json` after each one, and a rerun skips cases already scanned with this engine version.

None of this says whether a commit really fixed a bug. That is judged separately, and only fixes judged real count toward "caught X of Y".

```bash
shipshape corpus mine-export sheets/             # Markdown sheets: commit message and diff per case
shipshape corpus mine-import answers.json        # store AI judgements
shipshape corpus mine-export spot/ --spot        # ten cases for a person to check
shipshape corpus mine-import mine.json --person  # a person's judgements win
```

A judge decides for each case whether the commit really fixes that kind of bug (`y`, `n` or `?`), whether a static check could have found the bug in the code before the fix (`yes`, `maybe` or `no`), and what the bug was. Sheets show the commit and its diff, never Shipshape's outcome, so the judgement can't lean on it. Notebook noise (run counters, outputs, images) is left out of the diffs. Sheets contain other people's code, so keep them out of git. AI judges go first and a person checks a seeded sample, half from the AI's "yes" verdicts. A person's verdict wins, and the AI's stays beside it, so `mine-report` can show how often the two agree. `mine-report` then counts only fixes judged real and lists the real bugs Shipshape missed by how detectable they are, which is the input for new rules.
