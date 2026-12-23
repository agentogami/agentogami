"""The agent that designs and builds is called "Brain" in every sentence a person reads: the Go live card's fix line, the
project record, the platform's turn after new answers and the build card's refusals. Offline: reads the sources' own sentences.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

HOSTS = Path(__file__).resolve().parents[2] / 'agentogami' / 'hosts'


def _sentences(name):
    """Every string the module can say (docstrings apart), an implicit concatenation joined as the reader sees it."""
    tree = ast.parse((HOSTS / name).read_text(encoding='utf-8'))
    docs = {id(node.body[0].value) for node in ast.walk(tree)
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and ast.get_docstring(node) is not None}
    return [node.value for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs]


@pytest.mark.parametrize('name', ['start_refusal.py', 'project_record.py', 'improve_on_feedback.py', 'buildspec_destination.py'])
def test_no_sentence_calls_the_brain_the_designer(name):
    found = [text for text in _sentences(name) if re.search(r'\bthe designer\b', text, re.IGNORECASE)]
    assert not found, found
