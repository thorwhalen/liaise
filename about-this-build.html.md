# About this build

This documentation was built on **2026-12-21 10:08 UTC** from commit 1ab7b7b on branch main, for **liaise 0.1.30** (from pyproject.toml).

#### WARNING
The documentation and the package may be misaligned:

- The documented version (0.1.30) is behind the latest release on PyPI (0.1.31): `pip install liaise` gives newer code than these docs describe.

## Source

|                     |                                          |
|---------------------|------------------------------------------|
| Commit              | 1ab7b7b8e472fea49ce6642c000b4b23e3b6d15a |
| Branch              | main                                     |
| Tags at this commit | none                                     |
| Working tree        | clean                                    |
| Remote              | https://github.com/thorwhalen/liaise     |

## Continuous integration

|              |                                                                               |
|--------------|-------------------------------------------------------------------------------|
| Repository   | thorwhalen/liaise                                                             |
| Run          | 50776568046                                                                   |
| Ref          | refs/heads/main                                                               |
| Event commit | 1ab7b7b8e472fea49ce6642c000b4b23e3b6d15a (in the history of the built commit) |

## Tools

|          |         |
|----------|---------|
| epythet  | 0.2.26  |
| Sphinx   | 9.1.1   |
| docutils | 0.22.4  |
| Python   | 3.12.16 |

## Configuration as resolved

|               |                                         |
|---------------|-----------------------------------------|
| theme         | auto (Sphinx theme pydata_sphinx_theme) |
| accent        | #635b00                                 |
| api_generator | autosummary                             |
| ignore        | tests/, scrap/, examples/               |
| agent_outputs | true                                    |
| aggregates    | md                                      |
| ai_artifacts  | true                                    |

## Package on PyPI

Latest release: 0.1.31, newer than the documented version (0.1.30).

## Reproduce

```bash
git clone https://github.com/thorwhalen/liaise && cd liaise
git checkout 1ab7b7b8e472fea49ce6642c000b4b23e3b6d15a
pip install "epythet==0.2.26"
epythet quickstart . --ignore tests/ scrap/ examples/
```

The same data, for machines: build_info.json (schema version 1).
