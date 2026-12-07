# Local sandbox materials bundle receipt

This records the bounded local assembly specified by [MATERIALS.md](MATERIALS.md)
and [materials.lock.json](materials.lock.json), implementing . The ZIP is
retained in controlled local storage; its actual location and execution record
are recorded outside Git. This receipt contains no download URL or recipient.

| Subject | Recorded identity |
| --- | --- |
| Source commit | `d271c47ebfc6f64fcc46ef5f77060213b3c6720c` |
| Artifact filename | `agentogami-04.57-materials.zip` |
| ZIP SHA256 | `bd459517d04f6514efcc63c1659063f32c77ed528d3fb2f442bc2402e1b45657` |
| ZIP length | 348,084,726 bytes |
| ZIP entries | 386 files; no directory entries or duplicates |
| Uncompressed member length | 347,995,636 bytes |
| Source packet manifest SHA256 | `78a99465c485a35dd433976f993309c8ac1b1731c3051ea088e75934980a8b46` |
| Committed native lock SHA256 | `e4b2c80f86368e6f3457b27116d3105b0ab1e33f20753a99429a12cc3e48a690` |
| Committed materials lock SHA256 | `5fb79f6179f48255b574efdb8405463f92abe7ea85399949836706273ba9406c` |
| Committed MATERIALS.md SHA256 | `0d2d793ecf9f1e70bbf4c93846610df6adc0b881bda12090c771258d75f29391` |

The exact portable layout contains the 228 source packet members, their pinned
v2 manifest, 154 retained notice files, and the three committed handoff/lock
files. All three Git files use their committed blob bytes. The two existing
final-LF rules apply only to the pandas and python-dateutil notices. No other
source or notice bytes were rewritten; original inputs were preserved.

The one-off assembler used Python 3.11.9 standard-library ZIP streaming with
stored entries. Before assembly it checked disk space and resolved every listed
input within the named packet or native-inputs root. It rejected absolute or
escaping member names, compared the manifest with the lock, and verified every
input length and SHA256 while writing. Streaming readback then verified exact
ZIP membership, every archived length and SHA256, and the ZIP's final identity.
The focused artifact-integrity command exited **0** with:

```text
PASS: 386 exact ZIP members verified; distribution_ready=false
```

The controlled evidence retains the exact command, environment, assembler,
assembler SHA256, input identities and local artifact location. The assembler
SHA256 is `41137d1ef2570e339e7197213ff7dc61e22d69cc8d569ad11f2cff0c10c83021`.
No acquired script or source archive was executed or extracted. No acquisition,
installation, build, runtime/native acceptance or pytest suite was run for this
reversible artifact assembly. Independent artifact/receipt review follows.

**`distribution_ready=false`.** Intended recipients, delivery method,
distribution arrangement, applicable conveyance facts, public helper/NAT IP,
destination-side address observation and deployment record remain unset or
unverified. The original lock's distribution fields remain unchanged. Retain
the scope clarification and all evidence limits in MATERIALS.md; this receipt
does not establish distribution clearance, deployment acceptance or whole-04.57
completion.
