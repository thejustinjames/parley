# Security

Parley runs model calls with your API keys and keeps a complete record of what models were
shown and said. Please report a vulnerability privately rather than in a public issue.

## Reporting

Use GitHub's private vulnerability reporting on this repository (**Security → Report a
vulnerability**). Include what is affected, how to reproduce it, and what an attacker gains.
There is no bounty and no promised response time; reports are read and fixed as time allows.

## In scope

- Reaching a route without the token it requires, or a judge token reaching more than judging.
- Revealing arm, model, run or the answer key to a blind evaluator or to a model.
- Changing or deleting evidence without it being detected.
- Getting text past the quarantine into a model's instructions.
- Leaking an API key into events, logs, bundles or the console.

## Out of scope

- Running with `PARLEY_DEV_NO_AUTH=1`, or exposing the console to a network without TLS.
- What a model says. Parley records it; it does not vouch for it.

See [docs/threat-model.md](docs/threat-model.md) for what the lab protects and how.
