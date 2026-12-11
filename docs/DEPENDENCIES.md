# Dependency maintenance

Concept: Mukesh Kesharwani
Contact: mukesh.kesharwani@adobe.com

## Python

Python 3.11+ is required. Direct dependencies live in
[`requirements.in`](../requirements.in) and
[`requirements-dev.in`](../requirements-dev.in). The generated requirements
files pin transitive dependencies too. Regenerate runtime first, because
development resolution is constrained by its pins:

```sh
uv pip compile --upgrade --universal --python-version 3.11 --no-build requirements.in -o requirements.txt
uv pip compile --upgrade --universal --python-version 3.11 --no-build requirements-dev.in -o requirements-dev.txt
python -m pip install -r requirements.txt -r requirements-dev.txt
python -m pytest
python -m pip_audit --strict -r requirements.txt -r requirements-dev.txt
```

Do not install development dependencies on devices. ARMv6 uses piwheels
with public PyPI fallback; neither index is treated as higher priority by
pip. PyPI-only wheel hashes would reject independently built piwheels
artifacts, so these requirements pin versions without artifact hashes.

psutil 7.2.2 has no ARMv6 wheel. The deployment installs `build-essential`
and `python3-dev` on 32-bit ARM so it can compile from source. Run a full
deployment, not `--skip-deps`, to provision these prerequisites on existing
devices. Compilation on a Pi Zero W may be slow. Hardware installation,
resource use and live SSO/VPN behavior still require on-device validation.

## Browser libraries

[`package.json`](../app/static/vendor/package.json) and its npm lockfile
record Chart.js and htmx releases. The browser loads committed bundles,
not `node_modules`. An npm version or lockfile update alone does **not**
update those bundles.

After updating the manifest, regenerate its lockfile with
`npm install --package-lock-only --ignore-scripts --prefix app/static/vendor`.
Fetch the exact releases with `npm pack --ignore-scripts`, verify the
archives against the registry's `dist.integrity`, and replace:

| npm package | Archive member | Committed bundle |
| --- | --- | --- |
| chart.js | `package/dist/chart.umd.min.js` | `app/static/vendor/chart.umd.min.js` |
| htmx.org | `package/dist/htmx.min.js` | `app/static/vendor/htmx.min.js` |

Preserve the upstream licenses alongside the bundles, and update the
release hashes in [`tests/test_dependencies.py`](../tests/test_dependencies.py).
That test rejects manifest-only updates or modified bundle bytes. Run
`npm audit --prefix app/static/vendor` and verify the dashboard chart and
page navigation in a browser. htmx is now 2.x; this project currently has
no `hx-*` attributes or application calls to its API.

## GitHub and deployment sources

There are no Git submodules. The inventory workflow uses release-commit
pins for GitHub Actions. Its cdxgen dependency and patched transitive
overrides live in [`tools/inventory/package.json`](../tools/inventory/package.json)
and its lockfile. The latest cdxgen release still allows vulnerable
transitive versions; the overrides select fixed releases. Keep the
overrides until upstream dependency ranges include those fixes, and
smoke-test both inventory commands after updates. Install with
`npm ci --ignore-scripts --prefix tools/inventory` and audit with
`npm audit --prefix tools/inventory`.

cdxgen can omit the parent component's version for nested npm projects.
The workflow restores it only after verifying that the component's name
and versioned package URL identify this release. Local offline generation
can inventory the dependency manifests but cannot produce Atom
reachability/usage slices without its analysis tooling. These inventories
are not proof of exhaustive cryptographic call-site coverage.

Use `--exclude '**/.venv/**' --exclude '**/venv/**'` for local generation,
as in the workflow. Otherwise ignored local environments can contribute
stale installed versions alongside the current requirement pins.

Offline JAR inspection can infer incorrect Maven coordinates from dotted
filenames or split hyphenated versions incorrectly. Preserve previously
verified coordinates only when the embedded JAR basename and full namespace
set are unchanged, and verify the version against the filename suffix.
Update matching component and dependency references together. Do not reuse
old identity metadata for changed artifacts.

The ACME installer
uses acme.sh 3.1.8 at commit
`b97f768379c96213161ff2f8d2ae8a67dbf0411b`, verifies the source archive's
SHA-256 before extraction, and refreshes existing installations even when
their certificate is still valid. Automatic client upgrades are disabled;
certificate renewal cron remains enabled. Review the release, commit and
archive checksum together for subsequent updates.

Dependabot checks Python, JavaScript, inventory tooling and Actions weekly. The inventory
workflow runs tests and Python/npm advisory checks on changes, weekly,
and on demand. Review acme.sh manually, and refresh
browser bundles when merging npm update PRs.

## Scope of assurance

Advisory results are point-in-time checks, not a guarantee of security.
Registry advisories do not establish whether an application path is
exploitable. OS packages, kernels, WireGuard binaries, the external
Authentik service and existing device installations are not updated by
editing this repository; use the documented maintenance process and
validate those systems separately. No production device is contacted by
the repository dependency checks.

## Verification on 2026-12-11

- Python runtime/development requirements: no known advisories reported by
  pip-audit 2.10.1.
- Browser dependencies and patched inventory tooling: zero npm audit
  vulnerabilities.
- Pinned Actions releases and the acme.sh commit: no matches returned by
  OSV; coverage for standalone shell projects may be incomplete.
- Regression suite: 70 passing tests in an offline, read-only-source
  Python 3.12 container. Two upstream HTTPX deprecation warnings remain.
  Python 3.11 resolution was checked; its test execution is configured in CI.
- Both inventory commands completed offline with patched tooling and
  current dependency versions: 261 SBOM components and 62 CBOM components.
  Atom usage/reachability analysis was unavailable in the local container.
- Pinned acme.sh reinstallation was exercised offline with dummy account
  and certificate files; the certificate fixture survived and automatic
  client upgrades were disabled. No real renewal or deployment was run.
