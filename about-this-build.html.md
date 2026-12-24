# About this build

This documentation was built on **2026-12-24 07:59 UTC** from commit 7418b37 on branch main, for **liaise 0.1.34** (from pyproject.toml).

#### NOTE
Nothing suggests a mismatch: the tree was clean at the commit above, and the documented version is the one on PyPI.

## Source

|                     |                                          |
|---------------------|------------------------------------------|
| Commit              | 7418b3713e15cb81aa64a7d19bc810c8f9dcaff2 |
| Branch              | main                                     |
| Tags at this commit | none                                     |
| Working tree        | clean                                    |
| Remote              | https://github.com/thorwhalen/liaise     |

## Continuous integration

|              |                                                                               |
|--------------|-------------------------------------------------------------------------------|
| Repository   | thorwhalen/liaise                                                             |
| Run          | 51540609595                                                                   |
| Ref          | refs/heads/main                                                               |
| Event commit | 7418b3713e15cb81aa64a7d19bc810c8f9dcaff2 (in the history of the built commit) |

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

Latest release: 0.1.34, the same as the documented version.

## Reproduce

```bash
git clone https://github.com/thorwhalen/liaise && cd liaise
git checkout 7418b3713e15cb81aa64a7d19bc810c8f9dcaff2
pip install "epythet==0.2.32"
epythet quickstart . --ignore tests/ scrap/ examples/
```

The same data, for machines: build_info.json (schema version 1).
