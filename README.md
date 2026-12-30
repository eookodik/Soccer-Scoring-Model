# Soccer-Scoring-Model

Structured FPL/ESPN squad feeds, continuous replacement-player and tactical
adjustments, and chronological Over 2.5 and Over 3.5 recommendations for eight leagues.

- [Daily tables and PLAY/PASS scorecard](results/README.md)
- [Machine-readable slate](results/daily_slate.json)
- [Methodology, data limitations, grading and export schema](docs/RULES.md)

## Run

```sh
pip install -r requirements.txt
python -m unittest discover -s tests -q
export ODDS_API_KEY=your_key
python scripts/production.py
```

Tests use local fixtures and reject unexpected network access. The production
command requires network access and a real Odds API key.

Actions -> Soccer Production Slate -> Run workflow refreshes immediately.
Scheduled refreshes run three times daily. After publication the workflow sends
a `model-updated` dispatch to Cross-Sport-Parlay-Builder. Configure `GH_PAT` with
access to that repository and contents write permission; an unavailable dispatch
with only the repository-scoped default token warns, while a failed configured
PAT dispatch fails the workflow.
