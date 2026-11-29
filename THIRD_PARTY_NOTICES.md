# References and third party notices

The implementation was developed with AI assistance for this project. Architectural references inspected on 2026-10-28:

- mini-swe-agent, SWE-agent organization, MIT: https://github.com/SWE-agent/mini-swe-agent and its LICENSE.md. Reference: small model/environment/agent interfaces and a bounded trajectory loop.
- OpenHands Software Agent SDK, OpenHands organization, MIT: https://github.com/OpenHands/software-agent-sdk and its LICENSE. Reference: workspace, events and frontend/backend boundaries.
- Inspect AI, UK AI Security Institute, MIT: https://github.com/UKGovernmentBEIS/inspect_ai and its LICENSE. Reference: task/solver/scorer separation, explicit sandbox and evaluation logs.

No upstream framework source has been vendored into this version and no upstream benchmark result is claimed. Dependencies retain their own licenses. The three fixture repositories and demonstration fixes are authored for this project based on previously observed bug patterns, not third-party benchmark samples.

DeepSeek is an external API provider. Runtime usage follows the user's own account configuration. Credentials are excluded from source, fixtures, logs and public reports.

The frontend bundles React under the Meta Platforms MIT license and self-hosts JetBrains Mono under SIL Open Font License1.1. Exact notices are retained in licenses/React-MIT.txt and licenses/JetBrainsMono-OFL.txt, and the static distribution includes THIRD_PARTY_LICENSES.txt. These components retain their original licenses.

The optional QuixBugs benchmark downloader pins jkoppel/QuixBugs revision
4257f44b0ff1181dedaedee6a447e133219fcebf. Upstream identifies its license as MIT
(Copyright 2017–2019 James Koppel) and separately provides historical IP context
in legal_notes.txt. The dataset directory is generated locally. Published
benchmark request/response artifacts reproduce source and test excerpts;
[docs/QUIXBUGS_NOTICE.txt](docs/QUIXBUGS_NOTICE.txt) retains both upstream notices.
Results reported here are our own paired execution, not upstream benchmark scores.

## Pinned real regression inputs

The operator-only benchmark reads exact Git objects from the upstream repositories in
[the candidate manifest](artifacts/real-bugs-candidates.json). Each candidate records
the repository and both full commit IDs. Its upstream fix is available at
`https://github.com/<repository>/commit/<fix_commit>`. The local cache contains
upstream sources, full unit-test files, and upstream notices. Only case metadata is
committed here. No rights to the projects or their test data are transferred.

| Project | Source and upstream notice |
|---|---|
| cachetools | Thomas Kemmer and contributors, MIT, `LICENSE` |
| bracex | Isaac Muse and contributors, MIT, `LICENSE.md`. The brace tests credit juliangruber/brace-expansion. |
| tokenize-rt | Anthony Sottile and contributors, MIT, `LICENSE` |
| inflection | Janne Vanhala and contributors, MIT, `LICENSE` |
| addict | Mats Julian Olsen and contributors, MIT, `LICENSE` |
| toolz | Matthew Rocklin and contributors, BSD-3-Clause, `LICENSE.txt` |
| dacite | Konrad Hałas and contributors, MIT, `LICENSE` |
| uritemplate | Dual Apache-2.0 or BSD-3-Clause. The downloader also keeps the upstream license choice and both license texts. The URI template test fixtures carry their own Apache-2.0 notice in their LICENSE or README. |
| colorama | Jonathan Hartley and contributors, BSD-3-Clause, `LICENSE.txt` |
| mccabe | Ned Batchelder, Tarek Ziade, Florent Xicluna and contributors, Expat/MIT, `LICENSE` |
| tinydb | Markus Siemens and contributors, MIT, `LICENSE` |
| multimethod | Aric Coady and contributors, Apache-2.0, `LICENSE.txt` |
| mdurl | Vitaly Puzrin, Alex Kocharin, Taneli Hukkinen and contributors, MIT, `LICENSE` |
| pyiso8601 | Michael Twomey and contributors, MIT, `LICENSE` |
| affine | Sean C. Gillies and contributors, BSD-3-Clause, `LICENSE.txt` |
| durationpy | Ilia Choly and contributors, MIT, `LICENSE` |
| deepmerge | Yusuke Tsutsumi and contributors, MIT, `LICENSE` |
| humps | Nick Ficano and contributors, MIT, `LICENSE` |
| blinker | Jason Kirtland and contributors, MIT, `LICENSE.txt` |
| more-itertools | Erik Rose and contributors, MIT, `LICENSE` |

The screening manifest also records reviewed exclusions from python-humanize/humanize
(MIT), Suor/funcy (BSD-3-Clause), uiri/toml (MIT), and python-semver/python-semver
(BSD-3-Clause). The benchmark does not distribute the source of excluded projects.

## Operator dependency regressions

The [registered cases](deploy/dependency-repos/cases.json) identify the source, test and notice files and the exact commits and archive hashes. The following MIT-licensed projects are downloaded by the operator. The upstream notices accompany every private snapshot.

- Munch, David Schoonover and contributors (LICENSE.txt).
- python-frontmatter, Chris Amico, Glass Eye Media LLC and contributors (LICENSE).
- python-slugify, Val Neekman, Neekware Inc. and contributors (LICENSE).

The separately installed wheels retain their own licenses. [six 1.17.0](https://pypi.org/project/six/1.17.0/) and [PyYAML 6.0.3](https://pypi.org/project/PyYAML/6.0.3/) identify MIT. [text-unidecode 1.3](https://pypi.org/project/text-unidecode/1.3/) lists Artistic and GPLv2-or-later licensing. This repository distributes wheel hashes and build recipes. The upstream archives, wheel contents and generated dependency images remain local.
