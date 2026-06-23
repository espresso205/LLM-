"""Pytest configuration: make the llm-scheduler package importable.

Adds the repo root to sys.path so ``from shared...`` and ``from gateway.app...``
work without requiring an installed package.
"""
import os
import sys

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
