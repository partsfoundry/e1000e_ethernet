# Dependabot pin moves

`partsfoundry/crate-workflows` supplies `.github/dependabot.yml` as a shared copy and its template covers only the root workspace. `fuzz/` and `tests/qemu-smoke/` hold workspaces of their own with their own `Cargo.lock`, and `tests/qemu-smoke/run.sh` builds with `--locked`. `ethernet_physical_layer_device` pins `ethernet_link_state`, so a Dependabot pull request that moves the root `ethernet_link_state` pin alone leaves two copies of the crate in `Cargo.lock` and leaves both nested locks on the old tag.

`.github/workflows/dependabot-locks.yml` runs on a Dependabot cargo pull request that moves a release-tag pin in the root manifest. It moves `ethernet_physical_layer_device` to the newest release tag that pins the new `ethernet_link_state` tag, copies the root `memory_address_kinds` pin into the two nested manifests, refreshes the three locks, and pushes one commit to the pull request as the release app. The commit carries `[dependabot skip]`, so Dependabot keeps rebasing the branch, and the arm workflow marks the pull request for a dependency review.

When no `ethernet_physical_layer_device` release tag pins the new `ethernet_link_state` tag, the job fails and adds `held-by-lane` with a comment that names what it waits for. Cut the physical layer device release first, then run the `dependabot locks` workflow from the Actions tab with the pull request number; the job moves both pins, removes the hold, and pushes the commit.

## BUGS

- The job cannot cut the `ethernet_physical_layer_device` release; it waits for one that pins the new `ethernet_link_state` tag.
