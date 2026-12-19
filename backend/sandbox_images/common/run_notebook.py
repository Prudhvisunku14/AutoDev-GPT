"""Runs one notebook from top to bottom, as a reader would, and fails on the first cell that raises."""

import sys
from pathlib import Path

import nbformat
from nbclient import NotebookClient
from nbclient.exceptions import CellExecutionError

path = Path(sys.argv[1])
notebook = nbformat.read(path, as_version=4)
try:
    NotebookClient(notebook, timeout=240, kernel_name="python3", resources={"metadata": {"path": str(path.parent)}}).execute()
except CellExecutionError as exc:
    sys.exit(f"{path}: {str(exc)[-4000:]}")
print(f"{path}: {sum(c.cell_type == 'code' for c in notebook.cells)} code cells ran")
