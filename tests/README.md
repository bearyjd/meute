# Tests

Two suites, both runnable from the repo root:

    bash tests/test_meute.sh            # shell suite (bin/, lib/); slow, ~10 min
    python3 -m unittest discover tests  # python suite (lib/, tui/, web)

Both are hermetic: they build throwaway fixtures and never touch the real
`state/` or `reports/`. The shell suite shadows `claude` with a logged-in stub
placed first on PATH, so a real binary on the host is never invoked (set
`MEUTE_TEST_REAL_ENGINES=1` to opt out). They also pass in a minimal
environment, which is the quickest way to find an undeclared dependency:

    env -i PATH=/usr/local/bin:/usr/bin:/bin HOME="$(mktemp -d)" bash tests/test_meute.sh

Run long suites in the background and wait for the final `N passed, M failed`
line; do not read partial output as a result.
