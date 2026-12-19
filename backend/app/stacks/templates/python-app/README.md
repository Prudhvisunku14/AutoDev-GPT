# {{name}}

## Set up

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
copy .env.example .env
```

On Linux or macOS: `python3.12 -m venv .venv && .venv/bin/python -m pip install -r requirements.txt && cp .env.example .env`

## Test

```powershell
.venv\Scripts\python -m pytest
```
