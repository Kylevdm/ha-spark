# Agent instructions

## Branch per ticket

Implement every ticket in its own git branch. Include the ticket number in the
branch name, create or switch to that branch before editing ticket files, and
keep unrelated work out of its commits.

## Documentation

- Document intent, constraints and decisions, not what the code already shows.
- Check every claim against the code. Never describe unbuilt work as existing.
- One home per fact: update or link to the existing doc, and cut redundant text.
- Agents read ADRs, `AGENTS.md` and `CLAUDE.md`, often a few lines at a time. If available, load
  `writing-for-agents` before you edit one.
- An ADR states the decision that holds now, and why. When the decision changes, edit the text in place, cut
  what it replaces, and add the date, the reason and the issue to the status line. Git keeps the old text.
- Keep [the ADR index](docs/adr/README.md) in step: one row per ADR, saying when to read it.
- If available, load `technical-writing` to write docs and `unslop` to review them.

## Tests

- Prove an absence (no call, no write, no request) with a recorder: record each
  call, then assert the record is empty. Code that catches exceptions, such as
  the SoC monitor tick, swallows an assertion raised from a fake, so a raising
  stub passes on a wrong build.
