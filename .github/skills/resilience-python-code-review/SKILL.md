---
name: resilience-python-code-review
description: Review Python and PostgreSQL/Redis resilience code for locking, correctness, concurrency, durability, SQL, and performance defects. Use for code review in this resilience-engine-lab repository; always identify and review the current changed code.
---

# Resilience Engine Python Code Review

Perform a read-only, findings-first review. Do not edit files, create commits, or report speculative style advice.

## Select the review scope

Run Git commands from the repository root. Build the scope in this order:

1. Run `git status --short`, `git rev-list --count HEAD`, and `git diff --stat HEAD`.
2. If `HEAD` exists, the repository has exactly one commit, and the worktree has no tracked or untracked source changes, this is the initial invocation. Review the full tracked Python, SQL, test, and runtime-configuration surface; do not limit the review to the most recently touched file.
3. Otherwise, if staged or unstaged tracked changes or untracked source/config files exist, review `git diff HEAD` together with `git diff --cached`. Include untracked Python, SQL, test, and runtime-configuration files returned by `git status --short`.
4. If PR scope is available, review the full PR diff from the supplied merge base to `HEAD`. On a clean non-PR worktree, review the latest commit with `git diff HEAD^ HEAD`; for a merge commit, use `git diff HEAD^1 HEAD`.
5. If there is no `HEAD`, treat all non-generated source files as the review scope and say so in the final result.
6. Expand beyond changed lines only when needed to verify callers, transactions, lock ownership, queue semantics, state transitions, schemas, indexes, or tests. Do not report unrelated pre-existing issues.

Never silently omit untracked code from a dirty-worktree review. If a changed file cannot be read, state that as a review limitation rather than assuming it is correct.

## Review priorities

Look for high-confidence defects in these areas, in descending order:

### Locking and concurrency

- Check every lock boundary for missing locks, locks held too long, lock ordering inversions, self-deadlocks, inconsistent lock keys, and lock release paths.
- Trace PostgreSQL advisory locks, `SELECT ... FOR UPDATE`, `SKIP LOCKED`, row leases, expiry checks, fencing tokens, and compare-and-swap updates from acquisition through commit.
- Verify that ownership and fencing conditions are present on all terminal update and retry/outbox paths, not only on the initial claim.
- Check transaction ordering for deadlocks and for lock acquisition after external I/O.
- Check Redis ownership, stream consumer groups, pending-entry reclaim, acknowledgement timing, and races between claim/expiry and completion.
- Check Python async boundaries for blocking database, Redis, HTTP, filesystem, or CPU work on the event loop.
- Check shared in-memory state, cancellation, task shutdown, worker failure, duplicate delivery, and multi-worker races.

### SQL and durability

- Verify transaction boundaries, commit/rollback behavior, atomicity of state plus outbox/event writes, isolation assumptions, and exception paths.
- Compare SQL predicates with schema constraints and state values. Watch for nullable predicates, partial indexes, inconsistent timestamp/time-zone handling, integer overflow, and parameterization errors.
- Look for lost updates, duplicate inserts, retry races, stale lease owners, missing `ON CONFLICT` targets, and success responses before durable completion.
- Verify that retry, reconciliation, and recovery paths cannot duplicate state transitions or acknowledge durable work too early.
- Recognize this lab as at-least-once delivery with idempotent completion; do not claim lack of exactly-once semantics as a defect unless the actual idempotency boundary is broken.

### Python correctness and resilience

- Trace requests and worker jobs through validation, persistence, downstream calls, callback/reconciliation, and terminal state.
- Check queue, circuit-breaker, throttling, capacity, and health transitions for invalid ranges, impossible state combinations, starvation, and paths that cannot recover.
- Check timeout, retry, cancellation, partial-failure, and shutdown behavior. Failures must remain explicit; do not accept broad catches or success-shaped fallbacks.
- Check FastAPI/Pydantic boundary validation, authorization on internal endpoints, and consistency between public status and persisted state.
- Verify resource cleanup for database pools, Redis clients, HTTP clients, tasks, semaphores, and background workers.

### Performance and scale

- Identify N+1 SQL, full-table scans, missing useful indexes, repeated queries inside loops, unbounded reads, unbounded queues/tasks/retries, and pagination errors.
- Check bounded worker concurrency, connection-pool sizing, synchronous clients shared across event loops, payload construction, polling intervals, and hot-loop behavior.
- Check whether locks or transactions span retries, sleeps, HTTP calls, or large result processing.
- Check Redis stream trimming, pending-list growth, reclaim frequency, duplicate polling, and dashboard snapshot cost.
- Check algorithmic hot paths for avoidable repeated serialization, sorting, parsing, or allocation on the throughput-critical path.

### Tests

- Inspect changed tests and trace the failure scenario to the implementation. Flag missing coverage only for a concrete material regression risk introduced by the change.
- Run the smallest relevant test command when it is safe and available, normally `.venv/bin/python -m pytest -q <focused-files>`. Do not require Docker or external services for a basic review.

## Evidence standard

Only report an issue when all of the following are clear:

- The issue is introduced or materially affected by the selected change, or it is reached through a changed path in the initial full scan.
- The defect can cause an observable correctness, locking, durability, data-integrity, outage, or significant performance consequence.
- The explanation shows a concrete failure sequence and cites the changed line plus any necessary context.
- The severity and priority are justified.

Do not report formatting, naming, refactoring preferences, optional abstractions, theoretical concerns without a trigger, or unsupported security claims.

## Findings format

Return findings only, ordered by severity (`P0` to `P3`), then include a brief review summary only after the findings. For each finding provide:

1. Severity and a one-line title.
2. The exact file and line in Markdown link form, using an absolute path and 1-based line.
3. The triggering sequence or input.
4. The concrete impact.
5. The smallest fix direction.

If no defects meet the evidence standard, say `No findings.` Then mention the reviewed scope and any test command run. State limitations explicitly when dependencies, services, or a changed file could not be exercised.
