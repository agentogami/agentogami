"""04.48: pure port precautions before any workspace metadata or blob effect."""
from pathlib import Path

import pytest


def _module():
    import agentogami
    assert (Path(agentogami.__file__).parent / "capabilities/tasks/file_text.py").is_file(), (
        "04.48 requires proven coding edit/read/search precautions over workspace bytes")
    from agentogami.capabilities.tasks import file_text
    return file_text


@pytest.mark.parametrize("content,old,new,expected", [
    ("first\nlast\n", "first", "changed", "changed\nlast\n"),
    ("\ufefffirst\r\nlast\r\n", "first\nlast", "changed\nlast", "\ufeffchanged\r\nlast\r\n"),
    ("    first\n    last\n", "first\nlast", "changed\nlast", "    changed\n    last\n"),
    ("first\t =  1\n", "first = 1", "first = 2", "first = 2\n"),
    ("title = “before”\n", 'title = "before"', 'title = "after"', "title = “after”\n"),
])
def test_coding_file_edit_preserves_unicode_bom_line_endings_and_near_matches(content, old, new, expected):
    assert _module().replace_text(content, old, new, replace_all=False) == expected


@pytest.mark.parametrize("old,new", [("", "new"), ("   ", "new"), ("same", "same"), ("missing", "new")])
def test_coding_file_edit_refuses_empty_no_change_and_missing_anchors(old, new):
    module = _module()
    with pytest.raises(module.FileRefused):
        module.replace_text("same\nsame\n", old, new, replace_all=False)


def test_coding_file_edit_requires_unique_match_unless_all_replacements_are_explicit():
    module = _module()
    with pytest.raises(module.FileRefused):
        module.replace_text("same\nsame\n", "same", "changed", replace_all=False)
    assert module.replace_text("same\nsame\n", "same", "changed", replace_all=True) == "changed\nchanged\n"


def test_coding_file_read_pages_bound_lines_utf8_bytes_and_long_lines_honestly():
    module = _module()
    first = module.text_page("line\n" * 3000, offset=1, limit=2000)
    assert first["content"] == "line\n" * 2000 and first["next_offset"] == 2001
    assert first["truncated"] is True and first["cropped"] is False
    last = module.text_page("line\n" * 3000, offset=2001, limit=2000)
    assert last["content"] == "line\n" * 1000 and last["next_offset"] is None
    wide = module.text_page("é" * 3000 + "\n", offset=1, limit=2000)
    assert len(wide["content"].rstrip("\n")) <= 2000 and wide["cropped"] is True
    byte_bound = module.text_page(("é" * 1000 + "\n") * 100, offset=1, limit=2000)
    assert len(byte_bound["content"].encode("utf-8")) <= 50 * 1024
    assert byte_bound["next_offset"] is not None and byte_bound["cropped"] is False
