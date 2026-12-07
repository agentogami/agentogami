"""04.48: Git ignore precautions from Hermes rg and Pi fd, on logical paths."""
import pytest

from agentogami.capabilities.tasks.file_search import glob_match,pattern_path,visible_paths
from agentogami.capabilities.tasks.workspace import WorkspaceRefused


def test_coding_file_ignore_nested_anchored_escaped_negation_and_directory_rules():
    paths=("root.tmp","src/root.tmp","a.log","keep.log","src/a.log","src/keep.log",
        "ignored/keep.txt","logs/a.txt","logs/deep/a.txt","notlogs/a.txt","#literal","!literal",
        "with space.txt","[literal].txt","src/generated/a.txt","src/keep.tmp","src/nested/keep.tmp")
    sources=(("", "/root.tmp\n*.log\n!keep.log\nignored/\n!ignored/keep.txt\nlogs/\n"
                        "\\#literal\n\\!literal\nwith\\ space.txt\n\\[literal\\].txt\n"),
             ("src", "/generated/\n/keep.tmp\n!keep.log\n"))
    assert visible_paths(paths,sources)==("keep.log","notlogs/a.txt","src/keep.log","src/nested/keep.tmp","src/root.tmp")


def test_coding_file_ignore_reincludes_only_after_excluded_parent_is_unignored():
    paths=("build/a.txt","build/keep.txt","build/nested/a.txt","other/build/a.txt")
    assert visible_paths(paths,(("","build/\n!build/keep.txt\n"),))==()
    assert visible_paths(paths,(("","/build/\n!/build/\n/build/*\n!/build/keep.txt\n"),))==(
        "build/keep.txt","other/build/a.txt")


@pytest.mark.parametrize("pattern",["../*","/a/*","C:/a/*","a/../*","a\\*","~/*","a//b"])
def test_coding_file_glob_refuses_host_and_parent_aliases(pattern):
    with pytest.raises(WorkspaceRefused):
        pattern_path(pattern)


def test_coding_file_glob_segments_and_recursive_star_are_explicit():
    assert glob_match("a.txt","**/*.txt") and glob_match("src/deep/a.txt","**/*.txt")
    assert not glob_match("src/deep/a.txt","src/*.txt")
    assert glob_match("src/a.py","src/[ab].py")
