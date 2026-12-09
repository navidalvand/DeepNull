# Private owner-testing source candidate

A candidate is an exact Git source snapshot for the isolated **synthetic fixture** walkthrough. It is not a signed release, successful CI evidence, a deployment or publication approval, or a validated model. Keep the package private. The tracked source can be proprietary. The tool excludes generated and untracked files, but does not replace a tracked-source secret, data-rights or license review.

## Build and verify locally

Use trusted DeepNull tooling on Linux with Python 3.12 and `/usr/bin/git`. Start from a detached checkout of the exact **40-character lowercase Git SHA** you intend to package. Trust the checkout's local Git object store and any alternates; the generator does not independently re-hash Git object IDs. It does not use dirty or untracked checkout contents, the repository's working-tree attributes, hooks, remote or model services. It writes one uncompressed Git tar archive and one manifest to your existing private mode-`0700` directory. It will not replace either file.

```sh
CANDIDATE_SHA='replace-with-the-full-reviewed-commit-sha'
PACKAGE_DIR=$(mktemp -d)
python3 tools/release_source_manifest.py generate \
  --repo . --commit "$CANDIDATE_SHA" --output-dir "$PACKAGE_DIR"
```

The success line contains the exact SHA and the manifest SHA-256. A recipient must obtain both pins through an independent trusted channel, not from either downloaded file, its filename, or a hash recalculated from just the received manifest. Verify with a trusted copy of this tool; the verifier does not need a Git checkout or run Git.

```sh
TRUSTED_MANIFEST_SHA256='replace-with-the-independently-trusted-manifest-digest'
python3 tools/release_source_manifest.py verify \
  --commit "$CANDIDATE_SHA" --manifest-sha256 "$TRUSTED_MANIFEST_SHA256" \
  --archive "$PACKAGE_DIR/deepnull-source.tar" \
  --manifest "$PACKAGE_DIR/deepnull-source-manifest.json"
```

The tool recomputes the archive hash and selected source-file digests, checks the single migration chain against the runtime head, and fingerprints the required OpenAPI read schema without extracting or executing archive content. A matching checksum is not a signature, and it cannot help if the source commit or separately supplied digest is itself untrusted. No tag is created, and nothing is uploaded. For actual private fixture launch and teardown after reviewing the release evidence, use the [owner walkthrough](fixture-acceptance.md).
