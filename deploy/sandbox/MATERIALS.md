# Sandbox source-materials handoff

This is the portable inventory for the existing 04.57 source packet and the
approved sandbox image in [native-lock.json](native-lock.json). It records
available material under /and the delivery boundaries in /.
It performs no acquisition, installation, build, runtime activation or deployment.

**`distribution_ready` remains `false`.** The packet is prepared source material;
an actual distribution bundle/location and the applicable deployment record are
still unset. This document does not supply a source offer, distribution clearance,
public download URL or helper IP. Complete the [delivery runbook](DELIVERY.md)
with actual destination-observed fixed helper egress and deployment evidence.

## Exact identities

[materials.lock.json](materials.lock.json) is documentation data, not a new
runtime configuration or verifier interface. Its paths are relative to the
bundle layout below; original image notice paths are identified separately.

| Subject | SHA256 / immutable identity |
| --- | --- |
| Approved image manifest | `sha256:ad52492bc7d32b713c0ebd1c384e52d0c6b8937fe1908643ec09df7bff82711a` |
| Native lock, committed LF bytes | `e4b2c80f86368e6f3457b27116d3105b0ab1e33f20753a99429a12cc3e48a690` |
| Source packet `source-materials-manifest-v2.json` | `78a99465c485a35dd433976f993309c8ac1b1731c3051ea088e75934980a8b46` |
| Official NumPy 2.2.6 sdist | `e29554e2bef54a90aa5cc07da6ce955accb83f21ab5de01a62c8478897b264fd` |

The lock also records image config/archive/base identities and the approved
NumPy wheel hash. It reproduces the source manifest's 228 member paths, lengths
and hashes; the manifest itself is an additional file. Its 61 Debian source sets
map all 87 exact binary package/version records in the native OS inventory.
Their Debian artifacts total **313,269,580 bytes**. The NumPy sdist adds
**20,276,440 bytes**; metadata and retained investigation records are additional.
Each source set identifies its artifact paths and original binary notice
path/hash. No source archives are committed to this repository.

The official origin records are retained inside the packet:

| Packet-relative record | Contents |
| --- | --- |
| `debian-source-plan-official.json` | Exact source/version groups; official Release and Sources index references |
| `debian-source-preservation.json` | Every Debian artifact's official HTTPS origin, SHA256 and length |
| `numpy-provenance.json` | Official NumPy sdist origin/hash and bounded supplier/runtime observations |
| `verification.json` | Prior inert inspection results and declared limitations |
| `SCOPE-CLARIFICATION.md` | Governing interpretation of the packet's requirements and uncertainty |

Frozen metadata origins include Debian `trixie`, `trixie-updates` and
`trixie-security` Release records and `https://pypi.org/pypi/numpy/2.2.6/json`.
The exact artifact URLs remain in the pinned records. These are provenance
references, not instructions to acquire replacement material. Earlier failed
acquisition records and the original manifest stay preserved; the official plan
and final v2 manifest identify the prepared packet.

## Retained notices

`retained_notices.members` locks 154 files from the existing `native-inputs`
context. Keep their bytes and paths intact under `image-materials/`:

| Context-relative material | Files |
| --- | ---: |
| `THIRD_PARTY_NOTICES.md` | 1 |
| `licenses/base-doc/` | 85 |
| `licenses/base-common/` | 23 |
| `licenses/base-extra/` | 30 |
| `licenses/wheels/` | 14 |
| `licenses/agentogami/` | 1 |

These include the OS copyright/common texts, CPython and bundled Python/vendor
notices, added-wheel notices and project MIT licence. Binary mapping paths such
as `usr/share/doc/<package>/copyright` refer to the image; the retained copy is
`image-materials/licenses/base-doc/<package>/copyright` with the recorded hash.
Wheel and project notices retain their native-lock context paths.
The pandas and python-dateutil notices have the existing native-lock
`trim_committed_final_newline=true` flag: repository copies include one extra
final LF, which the approved native preparation removes before verifying the
locked original notice bytes. This handoff retains that exact flag and rule;
other notice bytes are unchanged.

## Bundle the already acquired files

The operator supplies the prepared packet from controlled material storage and
the exact existing image inputs. No user-specific filesystem location is part of
this handoff. Assemble a separate distribution location with this layout:

```text
<bundle>/
  MATERIALS.md
  materials.lock.json
  native-lock.json
  source-materials/
    source-materials-manifest-v2.json
    <all 228 source_packet.members, at their exact relative paths>
  image-materials/
    THIRD_PARTY_NOTICES.md
    licenses/<all retained_notices.members below licenses/>
```

1. Start with the exact manifest identified above. Copy its 228 named members
   plus the v2 manifest without extracting, executing or rewriting any source
   archive or retained script. Include the scope clarification, prior records,
   source artifacts, NumPy sdist and supplier-reference text. The original
   metadata may contain historical local acquisition paths; these are evidence,
   not bundle lookup paths. Resolve files using the relative inventory only.
2. Copy the 154 locked native-context notice files into `image-materials/`.
   When preparing them from repository `native-inputs/`, use the existing two
   explicit final-LF rules above, as in `prepare_sandbox_inputs` in
   `agentogami/testing/native_release.py`; remove exactly one final LF only for
   those flagged files, then verify their locked hashes. Do not run the native
   acquisition/build helper merely to assemble these already available notices.
   Export `native-lock.json` using its committed Git blob bytes. Text-normalizing
   tools or a CRLF checkout change its byte hash even when the JSON is equivalent;
   retain the pinned LF bytes. Preserve original packet and notice line endings.
3. Check the assembled paths, lengths and SHA256 values against this lock and
   the v2 manifest. Reject missing, changed, absolute or escaping paths; retain
   the source/version and binary mappings. Reuse intact reviewed material rather
   than reacquiring a newer archive from an origin URL. A changed image/native
   inventory requires an affected materials review; this lock covers the exact
   recorded subject, not an arbitrary replacement image.
4. Record the actual bundle location, bundle hash, intended recipients/delivery
   method, retained notice/source availability and applicable conveyance facts in
   the controlled operations record. Complete the deployment conditions in
   DELIVERY, including the actual stable public helper/NAT IP and independently
   observed destination-side address. Neither value is inferred from local tests.
   Keep `distribution_ready=false` while these supplied facts are unverified.

This layout is an assembly handoff, not a new source-offer service or prescribed
publication mechanism. The applicable source, notice, accessibility, retention
or relinking arrangements depend on the actual distribution; this inventory
does not settle those facts. Do not include credentials in the bundle/record.

## Evidence and limits

The independent readiness review verified all 228 packet hashes and the 87
binary/version mappings against the current native OS inventory. This handoff
reuses that unchanged proof. Its bounded consistency check verifies the pinned
manifest and small records, relative path/reference consistency, source-set
counts/mappings and retained notice identities. It does not repeat runtime or
native acceptance and does not claim a new binary rebuild.

`SCOPE-CLARIFICATION.md` supersedes broader remaining-gap wording in the packet's
earlier README. The complete GCC Runtime Library Exception 3.1 is preserved in
the NumPy licence and was considered for its libgfortran. The exact wheel
libgfortran/libquadmath source/build identity remains unestablished. Libquadmath
is separately identified as LGPL-2.1-or-later; the libgfortran exception is not
assumed to waive its terms. Debian gcc-14 sources map the named Debian binaries;
they are not substituted for unidentified wheel-runtime sources.

Release/InRelease bytes and cleartext equality were retained, but cryptographic
signature/key trust verification was not run. BinNMU buildinfo and reproducible
binary attestation were not gathered. These are disclosed evidence limits,
**not newly invented signature, exact GCC provenance, source or reproducibility
gates**. No conclusion of legal compliance or prohibition follows from these
unperformed checks alone. Preserve the scope clarification with the bundle.

Whole 04.57, actual distribution and deployment acceptance remain separate from
this bounded source/documentation readiness candidate.
