# {{name}}

## Set up

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

On Linux or macOS: `python3.12 -m venv .venv && .venv/bin/python -m pip install -r requirements.txt`

Put datasets in `data/` and write trained models to `models/`. Both folders are ignored by Git.

## Test

```powershell
.venv\Scripts\python -m pytest
```
