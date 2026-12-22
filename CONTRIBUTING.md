# Contributing

Parley is a research release. Issues and pull requests are welcome and are read when there is
time; there is no promise of a reply, a review or a release date.

## Before you open a pull request

- Run the tests: `.venv/bin/python -m pytest -q`. A change to storage should also pass against
  PostgreSQL (`PARLEY_TEST_PG_DSN`, see [docs/development.md](docs/development.md)).
- Keep the rules in [docs/development.md](docs/development.md). The ones that matter most:
  evidence is append-only, a configuration is never overwritten, a model is never substituted
  silently, and nothing an evaluator sees may reveal arm, model or run.
- One change per pull request, with a sentence on why.
- British English in docs and user-facing text.

## Issues

A good report says what you ran, what you expected, what happened, and the Parley version
(`/api/health` or the console's sidebar). Leave out API keys, tokens and anything from a task
bank you need to keep private.

## Licence

By contributing you agree that your contribution is licensed under the
[Apache License 2.0](LICENSE), as the rest of the project is.
