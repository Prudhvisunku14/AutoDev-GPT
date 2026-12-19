"""Which stack a request's own words point at, for the terminal, where a stack is chosen before GPT is asked anything.

Evidence is weighed, not matched first-come: each expression adds to its stack's score, and a stack is named only when the
evidence is strong. Otherwise the answer is None and the earlier, general rules decide. The dashboard does not use this:
there GPT chooses from the catalog while planning, and code checks the choice.
"""

from __future__ import annotations

import re

_B, _E = r"(?<![\w-])(?:", r")(?![\w-])"


def _any(*words: str) -> re.Pattern[str]:
    return re.compile(_B + "|".join(words) + _E, re.IGNORECASE)


STRONG_ENOUGH = 4
_EVIDENCE: dict[str, tuple[tuple[int, re.Pattern[str]], ...]] = {
    "next-app": ((6, _any(r"next\.?js", r"next 1\d")), (1, _any("react", "tailwind", "typescript"))),
    "node-app": ((6, _any(r"express(?:\.?js)?(?: (?:app|server|api|backend|service|rest))", r"(?:with|using|in|on) express", r"node(?:\.?js)", r"express\.js")), (4, _any(r"node (?:app|api|server|service|cli|script|backend)", "npm package")), (1, _any("javascript", "typescript"))),
    "cpp-cmake": ((6, re.compile(r"(?<![\w+])(?:c\+\+(?:\d\d)?|cpp)(?![\w+])", re.IGNORECASE)), (4, _any("cmake"))),
    "python-dl": ((6, _any("pytorch", "torch")), (4, _any("deep[- ]learning", "neural networks?", "cnn", "lstm", "gan", "vision transformer")), (1, _any("notebook", "gpu", "epochs?"))),
    "python-ml": ((6, _any("scikit-learn", "sklearn", "lightgbm", "xgboost", "catboost")), (4, _any("machine[- ]learning", "ml (?:model|pipeline|project)", "feature engineering", "jupyter", "ipynb")),
                  (3, _any("classifier", "regression model", "train(?:ing)? (?:a |the |an )?(?:\\w+ )?model", "churn", "credit risk")), (1, _any("notebook", "dataset", "pandas", "prediction"))),
    "python-rag": ((6, _any("rag", "retrieval[- ]augmented(?: generation)?")), (4, _any("vector (?:store|search|database|index)", "faiss", "embeddings?")), (2, _any("chatbot", "llm", "documents?", "pdfs?"))),
    "python-app": ((5, _any("sqlalchemy", "typer", "strawberry", "openpyxl", "beautifulsoup")), (3, _any("graphql", "postgres(?:ql)?", "redis", "web scraper", "excel")), (2, _any("python", "fastapi"))),
}  # fmt: skip
_WEB_FRONT = _any("website", "web ?site", "web ?page", "front[- ]?end", "react", "vite", "dashboard", "web app(?:lication)?", "full[- ]?stack")


def detect(text: str) -> str | None:
    """The stack the words clearly ask for, or None."""
    scores = {stack: sum(weight for weight, pattern in evidence if pattern.search(text)) for stack, evidence in _EVIDENCE.items()}
    best, score = max(scores.items(), key=lambda item: item[1])
    if score < STRONG_ENOUGH or list(scores.values()).count(score) > 1:
        return None
    if best.startswith("python-") and _WEB_FRONT.search(text):
        return None  # it also needs a front end, which a Python stack alone is not
    return best
