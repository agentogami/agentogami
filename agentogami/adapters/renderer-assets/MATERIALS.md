# Renderer inputs and distribution materials

The reviewed renderer is a trusted host injection. Preparing these artifacts does
not activate it in the stock host or give a model an execution/network capability.

From a source checkout, run its isolated interpreter with:

```
<python> scripts/renderer_release_inputs.py --output-dir <absolute-fresh-directory> --download-inputs --accept-locked-inventory
```

An optional `--builder` selects an existing Docker buildx builder. Acquisition uses
only the exact HTTPS URLs/SHA256 values in `inputs.lock.json` and immutable amd64
base image digests. It does not install packages into the host. All build RUN
steps and both complete image builds use `--network=none`. For offline operation,
preseed `output/inputs` with the locked downloads and load the two immutable bases,
then omit `--download-inputs`. An existing input with a different hash is refused;
use a fresh output directory to preserve an earlier failed or successful receipt.

`renderer-receipt.json` supplies `AGENTOGAMI_TEST_RENDERER_IMAGE`,
`AGENTOGAMI_TEST_RENDERER_BROKER_IMAGE` and `AGENTOGAMI_TEST_RENDERER_NSS_DEB`.
The first two are the values returned by `docker image inspect .Id`; they are
recorded separately from buildx's IID, OCI config/manifest digests and repository
digests. Do not substitute a registry reference or a sandbox repository pin for
the renderer test variables. NSS is a hash-verified **test-only** tool, mounted
only by the existing trusted-HTTPS fixtures; neither image contains that package.

The receipt includes exact source/context hashes, config, filesystem layer
identities, installed OS/source-package versions, Python distributions, required
browser/Node/modified-driver hashes, and every acquired material file's SHA256.
Raw command/exit records and stdout/stderr remain beside it. `materials/worker`
and `materials/broker` retain installed OS copyright/common licence files,
distribution metadata and bundled third-party notices. The exact modified
Playwright driver source is included alongside the original locked wheel; the
hash-checked patch and original provenance remain in this source tree.

Only unused full Chromium, Firefox and WebKit payloads are newly pruned. Their
exact directory inventory identities are in `unused_browsers.lock.json`; all
three preimages are checked before deletion, and any included notices are retained
under `/app/removed-browser-notices`. The fixed Chromium headless shell, Node and
every OS package/library are preserved. The earlier separately audited omission
of the standalone video-recording executable and its retained notice is unchanged.
A final scratch copy prevents omitted payload bytes from surviving in base layers.

The artifacts are for local tests. `distribution_ready` remains **false**. Bundled
notices and installed package inventories do not establish that all applicable
corresponding-source/build materials have been acquired. The lock records the
remaining concrete material gaps for the retained Chromium/native runtime and OS
packages. Review and retain those exact materials before distributing either image.
No release, deployment or whole-stage clearance is asserted by this helper.
