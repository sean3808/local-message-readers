# Triage Labels

Every triaged issue carries one of these five state labels.

| Label             | Meaning                                                      |
| ----------------- | ------------------------------------------------------------ |
| `needs-triage`    | Maintainer needs to evaluate this issue                      |
| `needs-info`      | Waiting on reporter for more information                     |
| `ready-for-agent` | Fully specified, ready for an agent to do without a person   |
| `ready-for-human` | Requires human implementation                                |
| `wontfix`         | Will not be actioned                                         |

## Category labels

`bug` and `enhancement` are the two category roles used by triage. Every triaged issue carries exactly one category label and one state label.

## Release labels (not triage)

These labels belong to the release process, not to triage. Keep them: removing one breaks the release notes or Dependabot.

| Label             | Used by                                                      |
| ----------------- | ------------------------------------------------------------ |
| `documentation`   | `.github/release.yml`: "Documentation" section               |
| `breaking-change` | `.github/release.yml`: "Breaking changes" section            |
| `dependencies`    | `.github/release.yml` and `.github/dependabot.yml`           |
| `skip-changelog`  | `.github/release.yml`: leaves the PR out of the release notes |
