"""04.48: manifest-only glob/.gitignore matching, no shell or host path reads.

Hermes file_operations_search.py:_search_files_rg/_search_with_rg and Pi
find.ts/grep.ts delegate ignored-directory pruning to rg/fd. Adapt that order
to our authoritative manifest using pathspec for Git ignore rules and Python's
fnmatch for individual glob segments.
The tree is bounded by the existing manifest byte cap, not a new count limit.
"""
import fnmatch
from functools import lru_cache
from pathlib import PureWindowsPath
import unicodedata

from pathspec import GitIgnoreSpec

from .workspace import WorkspaceRefused


def pattern_path(value):
    if (type(value) is not str or not value or unicodedata.normalize("NFC",value) != value
            or PureWindowsPath(value).drive or PureWindowsPath(value).root
            or value.startswith("~") or "\\" in value or any(ord(c)<32 for c in value)
            or any(p in {"", ".", ".."} for p in value.split("/"))):
        raise WorkspaceRefused()
    return value


def glob_match(path, pattern):
    parts, wanted = tuple(path.split("/")), tuple(pattern.split("/"))
    @lru_cache(None)
    def match(i,j):
        if j == len(wanted):
            return i == len(parts)
        if wanted[j] == "**":
            return match(i,j+1) or (i<len(parts) and match(i+1,j))
        return i<len(parts) and fnmatch.fnmatchcase(parts[i],wanted[j]) and match(i+1,j+1)
    return match(0,0)


def _rules(sources):
    # Hermes0a374d167 pyproject.toml:136 pins this matcher. The explicit pure
    # backend needs no optional native extensions; retain each source's scope.
    return [(base,GitIgnoreSpec.from_lines(text.splitlines(),backend="simple"))
            for base,text in sorted(sources,key=lambda row:(row[0].count("/"),row[0]))]


def visible_paths(paths, ignore_sources):
    rules=_rules(ignore_sources)
    def ignored(path):
        parts=path.split("/")
        # Git cannot re-include a child of an excluded directory. Evaluate each
        # ancestor with all applicable rules before visiting any descendant.
        for count in range(1,len(parts)+1):
            candidate="/".join(parts[:count])
            is_dir=count<len(parts)
            state=False
            for base,spec in rules:
                if base and not candidate.startswith(base+"/"):
                    continue
                relative=candidate[len(base)+1:] if base else candidate
                matched=spec.check_file(relative+("/" if is_dir else "")).include
                if matched is not None:
                    state=matched
            if state:
                return True
        return False
    return tuple(path for path in sorted(paths) if not ignored(path))
