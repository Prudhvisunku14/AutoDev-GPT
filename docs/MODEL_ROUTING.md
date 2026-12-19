# Model routing, budgets and resuming

With `LLM_ROUTING=tiered` every model request goes to the cheapest model that does it well, on OpenAI, Gemini or both. With `single` (the default) one OpenAI model plans and OpenCode writes the code, as before.

## Turn it on

| Where | How |
|---|---|
| Terminal | `devpilot setup --gemini-key` (stores the key encrypted and turns routing on), or `devpilot setup --routing tiered` if you only have an OpenAI key |
| Dashboard | in `.env`: `LLM_ROUTING=tiered`, `GEMINI_API_KEY` and/or `OPENAI_API_KEY`, and `CODING_LIVE_APPROVED=true` to let a model write code |

One key is enough. `devpilot doctor` shows the models you can use and their prices.

**Gemini's free tier:** models marked `free_tier` count as $0. If your Google project has billing enabled, set `GEMINI_FREE_TIER=false` (terminal: `setup --gemini-paid`), or the cap will not see that spending. Google uses content sent on the free tier to improve its products, so do not send private code that way.

## Which tier does what

| Tier | Work |
|---|---|
| 1 | Requirement analysis, choosing the next step, documentation tasks, commit messages |
| 2 | Plans for small projects (up to 6 requirements), acceptance criteria, all normal coding, repairs |
| 3 | The architecture of larger projects, and anything that failed twice at the tier below |

The rules are code (`app/llm/routing.py`), not prompts. The models and prices are data (`config/models.yaml`): **check the prices against your own pricing pages**, because the cap is enforced with them.

## What keeps spending inside the cap

1. Before a request is sent, its worst case must fit what is left: every input byte counted as a token, the whole output cap, and OpenAI's higher cache-write price.
2. If it does not fit, the output cap is lowered. If that leaves too little, a cheaper model is used. If none fits, nothing is sent and the run stops at its limit.
3. A request that may have been billed without an answer, such as a timeout, counts at its worst case before anything else is tried.
4. The reservation is saved before the send, so a crash cannot hide it.

## Rate limits and outages

A `429` puts that model aside for as long as the provider asks, and the next model answers: same tier first, then stronger, then weaker. A used-up daily quota, a refused key or an unknown model is put aside for an hour. Only when every model is waiting does DevPilot wait too, once, for at most 65 seconds. After that the run **pauses**, and the attempt does not count against the task.

## Fewer tokens

- The conversation is rebuilt from the database for each request. Steps from earlier states are shortened to their result.
- The coding engine gets the files a task or a failure names in full, the rest as outlines (classes, signatures, imports), and can ask for any file it still needs.
- Repairs send the failing output and the affected files, not the project. Small changes come back as edits.
- Project templates (Dockerfile, `.gitignore`, manifests) are written without a model.
- Requests of one state share a prefix, so the providers' prompt caches apply. The run page shows how much was cached.

## Resuming

| What happened | What to do |
|---|---|
| A rate limit, an outage, Ctrl+C, a crash or a closed laptop | `devpilot resume`, or **Resume build** on the run's page |
| The run reached its budget or another limit | `devpilot resume --max-usd 1.00`, or raise the limit in `.env`, restart and resume |

`devpilot runs` lists what can be resumed. Finished steps are never repeated, and what was already spent counts towards the new limit. A run that failed, was cancelled or completed stays ended.

Runs created before this version can be resumed too, if they are paused. A run that an earlier version stopped at a limit cannot: that version did not record where it stopped, and deleted its working copy at the next start.
