# Kinds of application (stacks), and adding one

DevPilot builds only what it can verify. Each stack has a Docker runtime that checks its projects with no network, and a runtime is trusted only after it has judged known working and broken projects correctly **on your computer**.

| Stack | For | Enable it with |
|---|---|---|
| `python-cli` | Command-line programs, standard library only | always ready |
| `static-html`, `react-vite` | Websites and React apps, judged in a real browser | `devpilot setup --web` |
| `python-app` | Services, REST and GraphQL APIs with a database, automation, rich command-line tools | `devpilot setup --stack python-app` |
| `python-fastapi` | FastAPI services, alone or with a React front end | `--stack python-fastapi` |
| `react-vite` as part of a full-stack project | The front end next to a FastAPI backend | `--stack react-vite` |
| `python-ml` | scikit-learn, LightGBM, XGBoost, CatBoost, notebooks | `--stack python-ml` |
| `python-dl` | PyTorch on the CPU | `--stack python-dl` |
| `python-rag` | RAG and LLM applications | `--stack python-rag` |
| `node-app` | Node.js services, APIs and tools, JavaScript or TypeScript | `--stack node-app` |
| `next-app` | Next.js sites and full-stack apps | `--stack next-app` |
| `cpp-cmake` | C++ programs with CMake | `--stack cpp-cmake` |

`devpilot setup --stack all` enables every one (several GB of images). A project may use only the packages its image holds; one that needs another is sent back to be written without it. To add a package, add it to the image's `requirements.txt` or `package.json` (with its lockfile) and run `setup --stack <stack> --rebuild`.

## The build loop

1. **Template:** the project's first files, without a model (`app/stacks/templates`).
2. **Write:** one plan task at a time, in a disposable copy.
3. **Parse:** every changed Python, JSON, TOML, YAML and notebook file, before any container starts.
4. **Verify in the sandbox:** lint, type-check, build, notebooks, tests, stopping at the first that fails (`backend/sandbox_images/common/stage_runner.py`). Packages are already in the image, so nothing is installed here.
5. **Repair:** the failing stage's own output and the affected files go back, at most three times, with a stronger model after two failures.

# Adding a stack

So a new framework is added as data plus a verified toolchain, never as an example prompt. These are the four parts, and all four are needed:

| Part | Where | What it says |
|---|---|---|
| 1. Catalog entry | `backend/app/stacks/catalog.yaml` | id, name, language, frameworks, description, test methods. GPT sees this list, with "can be built and tested now: yes/no" for each entry (`StackCatalog.describe`). |
| 2. Verification recipe | `backend/app/verification/recipes.py` (`RECIPES`) | The exact test command, its folder, its output parser, the packages its image provides, its limits, and how the evaluator's frozen acceptance suite runs. GPT and repository READMEs never supply a command. |
| 3. Runtime image | `backend/sandbox_images/<name>/Dockerfile` | An image with no network at run time, holding exactly the packages the recipe lists. Nothing is installed when a recipe runs. |
| 4. Approval | `devpilot setup --stack <stack>` (`app/cli/stackruntime.py`) | Records the image's exact ID on this computer, only after it passed its self-test in the sandbox. A rebuilt image must pass again. |

**Readiness.** A stack is verifiable when all four are in place (`verification.recipes.readiness`). The dashboard and `GET /api/v1/capabilities` show that readiness, and so do the Tools page and GPT's planning prompt.

**What happens without the parts:**
- With no verifiable stack at all, a full build is refused before anything is spent (`POST /runs/{id}/start` answers 409 with every stack's reason).
- A plan may still choose an unverifiable stack. The run then stops before coding, with the reason, and is never reported as built.

## Checklist

1. An entry in `backend/app/stacks/catalog.yaml`, with `notes` for the coding engine and a `template`.
2. A recipe: `_staged(...)` in `app/verification/recipes.py`. A new language also needs a profile in `stage_runner.py`.
3. `backend/sandbox_images/<folder>/Dockerfile` with pinned packages only.
4. Working and broken projects in `app/verification/stack_fixtures.py`. These are the self-test.
5. Words that point at it, in `app/stacks/detect.py`.

`tests/unit/test_stack_runtimes.py` checks that all the parts exist and agree. `RUN_DOCKER_TESTS=true pytest tests/integration/test_stack_runtimes_docker.py` runs the real images.
