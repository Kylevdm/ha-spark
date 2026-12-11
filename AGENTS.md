# Agent instructions

## Branch per ticket

Implement every ticket in its own git branch. Include the ticket number in the
branch name, create or switch to that branch before editing ticket files, and
keep unrelated work out of its commits.

## Documentation

- Document intent, constraints and decisions, not what the code already shows.
- Check every claim against the code. Never describe unbuilt work as existing.
- One home per fact: update or link to the existing doc, and cut redundant text.
- Never rewrite an accepted ADR's decision. Add a dated amendment or a superseding ADR.
- If available, load `technical-writing` to write docs and `unslop` to review them.

## Tests

- Prove an absence (no call, no write, no request) with a recorder: record each
  call, then assert the record is empty. Code that catches exceptions, such as
  the SoC monitor tick, swallows an assertion raised from a fake, so a raising
  stub passes on a wrong build.
