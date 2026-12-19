"""Tiny projects each runtime must judge correctly before it is approved: one that works, and ones broken in a known way."""

from __future__ import annotations

import json
from dataclasses import dataclass

from app.stacks import templates


@dataclass(frozen=True)
class Fixture:
    label: str
    files: dict[str, str]
    must_pass: bool
    says: str = ""  # part of the reason a broken one must fail with


def _python(requirements: str, code: str, test: str) -> tuple[Fixture, ...]:
    base = {"requirements.txt": requirements, "tool.py": code, "tests/test_tool.py": test}
    return (
        Fixture("working project", base, True),
        Fixture("project with a failing test", {**base, "tests/test_tool.py": test + "\n\ndef test_ac_009_fails():\n    assert 1 == 2\n"}, False, "1 failed"),
        Fixture("project with an undefined name", {**base, "tool.py": code + "\n\ndef broken():\n    return missing_name\n"}, False, "the lint stage failed"),
    )


_NOTEBOOK = {"nbformat": 4, "nbformat_minor": 5, "metadata": {"kernelspec": {"name": "python3", "display_name": "Python 3"}, "language_info": {"name": "python"}}}


def _notebook(source: str) -> str:
    return json.dumps({**_NOTEBOOK, "cells": [{"id": "a1", "cell_type": "code", "metadata": {}, "execution_count": None, "outputs": [], "source": source}]})


_ML = _python(
    "numpy\npandas\nscikit-learn\nlightgbm\nxgboost-cpu\ncatboost\npytest\n",
    "from catboost import CatBoostClassifier\nfrom lightgbm import LGBMClassifier\nfrom sklearn.datasets import make_classification\nfrom sklearn.model_selection import train_test_split\n"
    "from xgboost import XGBClassifier\n\n\ndef scores() -> dict[str, float]:\n    x, y = make_classification(200, 6, random_state=0)\n    a, b, c, d = train_test_split(x, y, random_state=0)\n"
    "    models = {'lgbm': LGBMClassifier(n_estimators=10, verbose=-1, n_jobs=1), 'xgb': XGBClassifier(n_estimators=10, n_jobs=1), 'cat': CatBoostClassifier(iterations=10, verbose=0, allow_writing_files=False, thread_count=1)}\n"
    "    return {k: float(m.fit(a, c).score(b, d)) for k, m in models.items()}\n",
    "from tool import scores\n\n\ndef test_ac_001_every_model_beats_chance():\n    assert min(scores().values()) > 0.6\n",
)
_NODE_PACKAGE = json.dumps({"name": "x", "private": True, "type": "module", "dependencies": {"express": "^5.3.0"}, "devDependencies": {"supertest": "^7.3.2", "typescript": "^7.1.2"}})
_NODE = {
    "package.json": _NODE_PACKAGE,
    "tsconfig.json": json.dumps({"compilerOptions": {"strict": True, "module": "nodenext", "target": "es2024", "noEmit": True, "types": ["node"], "skipLibCheck": True}, "include": ["src", "test"]}),
    "src/app.ts": 'import express from "express";\nexport const app = express();\napp.get("/health", (_req, res) => { res.json({ ok: true }); });\n',
    "test/app.test.ts": 'import assert from "node:assert/strict";\nimport { test } from "node:test";\nimport request from "supertest";\nimport { app } from "../src/app.js";\n\n'
                        'test("AC-001 health answers ok", async () => {\n  const r = await request(app).get("/health");\n  assert.deepEqual(r.body, { ok: true });\n});\n',
}  # fmt: skip
_NEXT = {
    **templates.render("next-app", project_name="Self test"),
    "src/app/page.tsx": 'import { Counter } from "@/components/counter";\n\nexport default function Home() {\n  return <main className="p-4"><h1>Self test</h1><Counter /></main>;\n}\n',
    "src/components/counter.tsx": '"use client";\nimport { useState } from "react";\n\nexport function Counter() {\n  const [n, setN] = useState(0);\n  return <button onClick={() => setN(n + 1)}>Count {n}</button>;\n}\n',
    "src/components/counter.test.tsx": 'import { fireEvent, render, screen } from "@testing-library/react";\nimport { expect, test } from "vitest";\nimport { Counter } from "@/components/counter";\n\n'
                                       'test("AC-001 counts clicks", () => {\n  render(<Counter />);\n  fireEvent.click(screen.getByRole("button"));\n  expect(screen.getByRole("button").textContent).toBe("Count 1");\n});\n',
}  # fmt: skip
_CPP = {
    "CMakeLists.txt": templates.render("cpp-cmake", project_name="selftest")["CMakeLists.txt"] + "add_library(core core.cpp)\nadd_executable(tests tests.cpp)\ntarget_link_libraries(tests core)\nadd_test(NAME ac_001_adds COMMAND tests)\n",
    "core.cpp": "int add(int a, int b) { return a + b; }\n",
    "tests.cpp": "int add(int, int);\nint main() { return add(2, 3) == 5 ? 0 : 1; }\n",
}

FIXTURES: dict[str, tuple[Fixture, ...]] = {
    "python-app": _python(
        "fastapi\nhttpx\nsqlalchemy\nstrawberry-graphql\nfakeredis\npytest\n",
        "import strawberry\nfrom fastapi import FastAPI\nfrom sqlalchemy import create_engine, text\nfrom strawberry.fastapi import GraphQLRouter\n\n\n@strawberry.type\nclass Query:\n    @strawberry.field\n    def two(self) -> int:\n"
        "        with create_engine('sqlite://').connect() as c:\n            return int(c.execute(text('select 1 + 1')).scalar_one())\n\n\napp = FastAPI()\napp.include_router(GraphQLRouter(strawberry.Schema(Query)), prefix='/graphql')\n",
        "import fakeredis\nfrom fastapi.testclient import TestClient\n\nfrom tool import app\n\n\ndef test_ac_001_graphql_reads_the_database():\n    assert TestClient(app).post('/graphql', json={'query': '{ two }'}).json() == {'data': {'two': 2}}\n\n\n"
        "def test_ac_002_redis():\n    r = fakeredis.FakeRedis()\n    r.set('a', 1)\n    assert r.get('a') == b'1'\n",
    ),
    "python-ml": (*_ML, Fixture("project with a notebook", {**_ML[0].files, "notebooks/report.ipynb": _notebook("import pandas as pd\nassert len(pd.DataFrame({'a': [1]})) == 1")}, True),
                  Fixture("project whose notebook raises", {**_ML[0].files, "notebooks/report.ipynb": _notebook("raise ValueError('bad cell')")}, False, "the notebook notebooks/report.ipynb stage failed")),
    "python-dl": _python(
        "torch\nnumpy\npytest\n", "import torch\n\n\ndef train() -> tuple[float, float]:\n    torch.manual_seed(0)\n    x, model = torch.randn(32, 3), torch.nn.Linear(3, 1)\n    y = x.sum(1, keepdim=True)\n    opt = torch.optim.SGD(model.parameters(), lr=0.1)\n"
        "    losses = []\n    for _ in range(50):\n        loss = torch.nn.functional.mse_loss(model(x), y)\n        opt.zero_grad()\n        loss.backward()\n        opt.step()\n        losses.append(loss.item())\n    return losses[0], losses[-1]\n",
        "from tool import train\n\n\ndef test_ac_001_loss_falls():\n    first, last = train()\n    assert last < first / 10\n",
    ),
    "python-rag": _python(
        "faiss-cpu\nnumpy\nopenai\ngoogle-genai\npypdf\npytest\n", "import faiss\nimport numpy as np\nimport openai  # noqa: F401\nfrom google import genai  # noqa: F401\n\n\ndef nearest(vectors: np.ndarray, query: np.ndarray) -> int:\n    index = faiss.IndexFlatIP(vectors.shape[1])\n"
        "    index.add(vectors.astype('float32'))\n    return int(index.search(query.astype('float32')[None], 1)[1][0][0])\n",
        "import numpy as np\n\nfrom tool import nearest\n\n\ndef test_ac_001_finds_the_nearest():\n    assert nearest(np.eye(4), np.array([0, 0, 1, 0])) == 2\n",
    ),
    "node-app": (
        Fixture("working TypeScript API", _NODE, True),
        Fixture("project with a type error", {**_NODE, "src/app.ts": _NODE["src/app.ts"] + 'export const n: number = "text";\n'}, False, "the types stage failed"),
        Fixture("project with a failing test", {**_NODE, "test/app.test.ts": _NODE["test/app.test.ts"].replace("ok: true", "ok: false")}, False, "1 failed"),
        Fixture("plain JavaScript project", {"package.json": json.dumps({"name": "x", "type": "module"}), "src/add.js": "export const add = (a, b) => a + b;\n",
                                              "test/add.test.js": 'import assert from "node:assert/strict";\nimport { test } from "node:test";\nimport { add } from "../src/add.js";\ntest("AC-001 adds", () => assert.equal(add(2, 3), 5));\n'}, True),
    ),
    "next-app": (
        Fixture("working site", _NEXT, True),
        Fixture("site that does not build", {**_NEXT, "src/app/page.tsx": 'export default function Home() {\n  const n: number = "text";\n  return <p>{n}</p>;\n}\n'}, False, "the build stage failed"),
        Fixture("site with a failing test", {**_NEXT, "src/components/counter.test.tsx": _NEXT["src/components/counter.test.tsx"].replace("Count 1", "Count 2")}, False, "1 failed"),
    ),
    "cpp-cmake": (
        Fixture("working program", _CPP, True),
        Fixture("program that does not compile", {**_CPP, "core.cpp": "int add(int a, int b) { return a + c; }\n"}, False, "the build stage failed"),
        Fixture("program with a failing test", {**_CPP, "core.cpp": "int add(int a, int b) { return a - b; }\n"}, False, "1 failed"),
    ),
}  # fmt: skip
_FASTAPI = {"requirements.txt": "fastapi\nhttpx\npytest\n", "main.py": "from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get('/health')\ndef health() -> dict[str, bool]:\n    return {'ok': True}\n",
            "tests/test_api.py": "from fastapi.testclient import TestClient\n\nfrom main import app\n\n\ndef test_ac_001_health():\n    assert TestClient(app).get('/health').json() == {'ok': True}\n"}  # fmt: skip
FIXTURES["python-fastapi"] = (Fixture("working service", _FASTAPI, True), Fixture("service with a failing test", {**_FASTAPI, "main.py": _FASTAPI["main.py"].replace("True}", "False}")}, False, "1 failed"))
_REACT = {
    "package.json": json.dumps({"name": "web", "private": True, "type": "module", "dependencies": {"react": "^19.3.1", "react-dom": "^19.3.1"}, "devDependencies": {"vite": "^8.4.4", "vitest": "^5.1.2", "typescript": "^7.1.2"}}),
    "src/Counter.tsx": _NEXT["src/components/counter.tsx"].replace('"use client";\n', ""),
    "src/Counter.test.tsx": _NEXT["src/components/counter.test.tsx"].replace("@/components/counter", "./Counter"),
}  # fmt: skip
FIXTURES["react-vite"] = (
    Fixture("working component", _REACT, True),
    Fixture("component with a failing test", {**_REACT, "src/Counter.test.tsx": _REACT["src/Counter.test.tsx"].replace("Count 1", "Count 2")}, False, "1 failed"),
    Fixture("component that does not compile", {**_REACT, "src/Counter.tsx": "export function Counter( {\n"}, False, "no tests ran"),
)
