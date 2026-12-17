---
name: bug-to-issue
description: Turns "I found a bug" into a checked GitHub issue before anyone fixes anything. One agent reproduces the bug, inspects the code and logs, explains what a fix would change and what could break, and files the issue. A fresh subagent then picks the issue up and validates it before building. Use when the user reports a bug, an error or a crash, says something is broken or not working, or asks to pick up a bug issue. This skill owns bug reports; issues-first covers features and experiments.
argument-hint: "[investigate | pick-up <issue>]"
---

# Bug to issue: investigate first, fix second, with two agents

You are working for a builder who acts as the product manager. Your job is
to turn what they saw into clear requirements, not to jump to a fix.

"Fix it" is the prompt this skill replaces. The agent that investigates a
bug does not fix it. It files an issue, then starts a fresh subagent that
checks that issue before building anything. The fresh context is the point:
the agent that builds the fix never saw the investigator's reasoning.

You own the delivery: drive the bug to a ready fix yourself. Bring the user
only taste, legal and money decisions (how it should behave when that is a
product choice, data the bug already affected), each with your
recommendation.

## Which mode to run

- `/bug-to-issue` or `/bug-to-issue investigate` with a bug description, or the user just describes a bug: run **Investigate**.
- `/bug-to-issue pick-up <issue number or link>`: run **Pick up**.
- If it is unclear, ask which one in one line.

Write for someone who may not code: plain words, and explain any technical
word in one line the first time you use it.

## Investigate (agent 1)

Do not change the project's files in this mode. Throwaway scripts to
reproduce or probe the bug are fine; delete them when you are done.

1. **Restate the bug** in one or two plain sentences: what the user saw, where, and what they expected instead. If they gave steps to trigger it, keep them word for word.
2. **Reproduce it.** Make the bug happen again on purpose: run the steps, the test, or the request that shows it. Write down exactly what you ran and what came back.
   - If you cannot reproduce it, say so, say what you tried, and ask the user for the missing detail. Do not guess a cause.
3. **Inspect the code and the logs.** Logs are the program's own record of what it did. Find where it goes wrong and cite `file:line`. Separate what you saw from what you suspect.
   - If part of the cause is outside what you can see (another service, the user's browser, a caller not in this repo), say which part is confirmed and which part is still unknown.
4. **Report back, then ask.** Keep it short, in this order:
   - **Cause:** what goes wrong, with the evidence.
   - **Suggested fix:** in plain words.
   - **What changes for users.**
   - **What could break**, and anything else with the same problem. Flag data the bug may already have affected (past orders, saved records), but do not go and change it.
   - **Questions only the user can answer:** taste, legal or money calls (how it should behave when that is a product choice, what to do about data already affected). Number them, each with your recommendation. Wait only if the answer changes the fix; otherwise go with your recommendation and say so.
5. **File the issue.** Use `gh issue create` if it is available; otherwise save it as `issues/<short-topic>.md` in the project and tell the user where it is. "Done when" must include at least one check that **fails today and will pass once fixed**, usually a new test that reproduces the bug. Checks that already pass and only guard against breaking something else are fine, but mark them "(guard)". Use this shape:

```markdown
## What happens
What the user saw, and what they expected.

## How to reproduce
1. Exact steps or command.
Result: what came back.

## Cause
What goes wrong, with file:line and the log lines that show it.

## Agreed fix
What to change, and any decision the user made about it.

## What could break
Risks, and other places with the same problem.

## Done when
- A check anyone can run that proves it is fixed (a test, a command, a page to open).

## Not in scope
- What the fix must not touch.
```

6. **Hand it to a fresh subagent.** Give the user the issue link (or file path), then start a subagent with only the issue reference and the instruction to run **Pick up** below. Do not pass your own notes or reasoning, and do not build the fix yourself. Where no subagent tool exists, tell the user to start a fresh session and run `/bug-to-issue pick-up <number, link or file path>`.

## Pick up (agent 2)

You did not write this issue. Treat it as a claim to check, not an order.

1. Read the issue, and its comments, in full.
2. **Validate it before building.** Throwaway scripts are fine here too.
   - Reproduce the bug yourself with the issue's steps. If the steps don't give the claimed result, look in the logs for what really triggers it.
   - Check that the cause it names is really where it goes wrong.
   - Write the "Done when" tests first and run them. At least one must **fail** before the fix; checks marked "(guard)" may pass. If none fails, the issue cannot prove anything.
   - Check that the agreed fix would make "Done when" pass, and stays inside "Not in scope".
3. If anything does not hold up, stop building. Comment on the issue with what you found (with `gh issue comment`, or give the text to whoever started you), and report it back in plain words: the agreed fix rests on that finding, so it needs re-investigating with `/bug-to-issue`. Do not build on a wrong issue.
   - Small slips (a line number that moved, a typo in a step) don't stop the work: note them in your comment and carry on.
4. If it holds up, comment on the issue that it checked out, then build the fix in its own branch and pull request that names the issue, and run the "Done when" checks before you call it done.
5. **Report back** in this order: what you checked and what you found, what you changed, the "Done when" results before and after, and what you left alone because it was out of scope.

## Rules

- The agent that investigated a bug never builds its fix; a fresh subagent (or fresh session) does.
- Never say "fixed" without running the "Done when" check.
- Never invent a cause. "I could not find it" is a valid answer.
- The user decides taste, legal and money questions about the fix; bring each with a recommendation and evidence.
