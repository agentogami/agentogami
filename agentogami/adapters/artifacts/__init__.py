"""Artifact storage: the implementations of `agentogami.contracts.ArtifactStore` (work item 02.12; design
section 10.1 L1003, section 12.1 L1145). Today there is one, on a local directory.
"""

from agentogami.adapters.artifacts.filesystem import FilesystemArtifactStore

__all__ = ["FilesystemArtifactStore"]
