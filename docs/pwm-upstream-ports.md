# Porting the PWM extension to a new upstream release

The `pwm/v0.71.3` branch starts at the exact upstream `v0.71.3` tag
(`9c68167`). The commits above that tag carry the PWM implementation,
regression tests and release validation separately. The production overlay is
the net change from upstream `v0.67.1` to `v0.67.1-pwm.17`. It includes
opt-in configuration, safe actuation, durable recovery and diagnostics as
well as the scheduler. The upstream manifest identifies the upstream version.

Use the existing PWM branch as the source for a new branch. Substitute the
verified upstream tag for `vX.Y.Z`:

```sh
# One-time setup if the upstream remote is absent.
git remote add upstream https://github.com/afewyards/ha-adaptive-climate.git
git fetch upstream --tags
git fetch origin pwm/v0.71.3
git switch -c pwm/vX.Y.Z origin/pwm/v0.71.3
git rebase --onto vX.Y.Z v0.71.3
git range-diff v0.71.3..origin/pwm/v0.71.3 vX.Y.Z..HEAD
git diff --stat vX.Y.Z HEAD
```

In the next cycle, use the newer PWM branch and its own upstream base tag in
the same two places. Preserve each release branch and tag as a reference.
If Git reports a conflict, keep the upstream behavior alongside the smallest
PWM hook needed. Pay particular attention to integration/platform setup,
heater dispatch, target changes, state attributes, and the learning Store
migration marker. Review the range diff and the complete overlay before
publishing.

Run the full test suite and the PWM comparisons before release:

```sh
python -m pip install -r requirements-test.txt ruff pyright
python -m pytest tests/ -q --tb=short
ruff check custom_components/ tests/ tools/
ruff format --check custom_components/ tests/ tools/
pyright custom_components/adaptive_climate/
python tools/compare_pwm_versions.py --output /path/to/local/comparison
git push -u origin pwm/vX.Y.Z
```

The comparison needs the historical fork commits locally. Fetch fork tags or
the corresponding older PWM branches if the clone lacks those commits.
Pushing a `pwm/**` branch runs the Linux suite on Python 3.11 and 3.12,
the persistence simulations, and real Home Assistant Store fault tests.
HACS and hassfest run separately. Run the optional recorded-input replays
locally with private traces. See
[stable budget windows](pwm-stable-budget-windows.md) and
[persistence and hydraulics](pwm-persistence-and-hydraulics.md).

Publish a prerelease from the exact successful branch commit under
`vX.Y.Z-pwm.N`, increasing `N` from the last PWM preview. Package the
integration directory from that commit and verify the downloaded ZIP against
it. Keep private recorder histories and replay inputs outside public assets.
The branch workflow validates the candidate. Release tagging and publishing
remain explicit steps.
