# About this build

This documentation was built on **2026-12-24 04:50 UTC** from commit e096c47 on branch main, for **liaise 0.1.32** (from pyproject.toml).

#### NOTE
Nothing suggests a mismatch: the tree was clean at the commit above, and the documented version is the one on PyPI.

## Source

|                     |                                          |
|---------------------|------------------------------------------|
| Commit              | e096c47640c6a6ca51c9d89c4328f6d7dad9aa60 |
| Branch              | main                                     |
| Tags at this commit | none                                     |
| Working tree        | clean                                    |
| Remote              | https://github.com/thorwhalen/liaise     |

## Continuous integration

|              |                                                                               |
|--------------|-------------------------------------------------------------------------------|
| Repository   | thorwhalen/liaise                                                             |
| Run          | 51512196367                                                                   |
| Ref          | refs/heads/main                                                               |
| Event commit | e096c47640c6a6ca51c9d89c4328f6d7dad9aa60 (in the history of the built commit) |

## Tools

|          |         |
|----------|---------|
| epythet  | 0.2.32  |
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

Latest release: 0.1.32, the same as the documented version.

## Reproduce

```bash
git clone https://github.com/thorwhalen/liaise && cd liaise
git checkout e096c47640c6a6ca51c9d89c4328f6d7dad9aa60
pip install "epythet==0.2.32"
epythet quickstart . --ignore tests/ scrap/ examples/
```

The same data, for machines: build_info.json (schema version 1).
