# 2026-12-31: server dependency update that removes orjson

Pull request: https://github.com/CollierKing/watchtalk/pull/9

## What changed

- fastapi 0.167.0, langchain 1.6.0, mlflow-tracing 3.18.1, fusetools 1.1.0 and
  ruff 0.17.7. Through langsmith and langgraph-sdk the lock file now has
  meteorjson 3.13.0 instead of orjson 3.13.0.
- The tracing test for a turn cancelled during a model call checks the
  `CancelledError` on the model span instead of the description `interrupted`.
- A new test covers `end_open_spans` with a span that is really left open.

## Why

orjson 3.13.0 has four advisories and no fixed release. The fork's 3.13.0
contains a fix for each: output space is reserved before every value and
closing bracket (CVE-2026-111186, CVE-2026-120506), a cached key is compared
before it is reused (CVE-2026-111182), and a released memoryview is refused
(CVE-2026-111189). A trigger for each one fails on orjson 3.13.0 and passes on
meteorjson 3.13.0.

langchain-core 1.9.2 ends the run of a cancelled model call itself
(https://github.com/langchain-ai/langchain/pull/42294). MLflow's callback then
ends the span with `str(CancelledError())`, which is empty, before
`end_open_spans` runs. The turn span still says `interrupted`, and nothing in
the server reads the model span's description.

## Follow-up

meteorjson is maintained until 2027-05-31, so the LangChain libraries need to
have moved off it by then.

## Permission gaps

None.
