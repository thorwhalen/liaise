# liaise.subjects

Subjects: the bodies of work liaise runs, each loaded from `subjects/<slug>.toml`.

A subject is one app or site. Its file says which conversations belong to it
(`bindings`, as correspond binding patterns), where the work happens, how it is
delivered, and its policy. The policy covers who is who (`people`), what each person
may do (`roles`, `permissions`) and at what authenticity grade (`grades`), whose
routing labels count as claims (`relays`, `claim_labels`), which brief a run reads
for each person (`briefs`), and how replies go out.

**One subject per polled conversation.** correspond keeps one listen cursor per
conversation, so two subjects polling the same one would starve each other:
[`load_subjects()`](#liaise.subjects.load_subjects) refuses that. Several bindings of one subject may share a
conversation (see [`poll_ref()`](#liaise.subjects.poll_ref)).

**Reviewing pull requests.** A `[review]` table turns on the review of pull requests
the subject’s partners open ([`ReviewPolicy`](#liaise.subjects.ReviewPolicy), [`liaise.review`](liaise.review.html.md#module-liaise.review)): whose, in
which repositories, whether liaise merges them, and how. Without the table, no pull
request is reviewed.

**An inert subject.** `active = false` declares a subject that no tick acts on. It is
loaded, validated, shown and used as gate context, but [`liaise.tick.run_once()`](liaise.tick.html.md#liaise.tick.run_once) polls
none of its bindings and starts, delivers, nudges and labels none of its cases, and
`liaise setup` refuses it. It is part of the file, not a hold, so `liaise unhold
global` does not lift it, and a reader of the file sees it.

Like [`liaise.config`](liaise.config.html.md#module-liaise.config), this module knows only the file’s shape and defaults.
Every real value lives under `~/.config/liaise/subjects/`, never in this package.
Every table has defaults, so a minimal subject file needs only:

```default
bindings = ["github:example/app?labels=partner:pat"]

[policy]
people = { "github:pat" = "pat" }
roles = { pat = "partner" }
```

### Module Attributes

| [`TAINTED_RUNS`](#liaise.subjects.TAINTED_RUNS)                  | `approve` (a run that read untrusted input needs the operator for any audience wider than them) or `send` (the subject waives that).                                                                                             |
|--------------------------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| [`DFLT_DELAY_MINUTES`](#liaise.subjects.DFLT_DELAY_MINUTES)            | Minutes a `delay` verdict holds a message in the outbox before the tick sends it (`policy.delay_minutes`; liaise #38); 0 sends it at once.                                                                                       |
| [`RECOMMENDED_DELAY_MINUTES`](#liaise.subjects.RECOMMENDED_DELAY_MINUTES)     | The window a subject that turns the outbox on is advised to use (liaise ADR 0003).                                                                                                                                               |
| [`DFLT_DELAY_STALE_MINUTES`](#liaise.subjects.DFLT_DELAY_STALE_MINUTES)      | Minutes past its release after which a held message goes to the operator instead of out (`policy.delay_stale_minutes`): nobody watched the window it relied on.                                                                  |
| [`DFLT_SUBJECTS_SUBDIR`](#liaise.subjects.DFLT_SUBJECTS_SUBDIR)          | Subject files live in this directory under the config root.                                                                                                                                                                      |
| [`REPLY_MODES`](#liaise.subjects.REPLY_MODES)                   | `direct` posts replies to the conversation; `draft` holds them for the operator.                                                                                                                                                 |
| [`DELIVERY_KINDS`](#liaise.subjects.DELIVERY_KINDS)                | `deploy` runs the delivery command; `pr_only` stops at a pull request.                                                                                                                                                           |
| [`DELIVERY_PERS`](#liaise.subjects.DELIVERY_PERS)                 | `batch` once per tick, for every case delivered in it; `issue` for each case, right after that case's outcomes.                                                                                                                  |
| [`WORKSPACE_KINDS`](#liaise.subjects.WORKSPACE_KINDS)               | Where a run works.                                                                                                                                                                                                               |
| [`GRADES`](#liaise.subjects.GRADES)                        | Authenticity grades, weakest first, as correspond names them.                                                                                                                                                                    |
| [`REF_WILDCARDS`](#liaise.subjects.REF_WILDCARDS)                 | What makes a binding's conversation part a glob, which v0.1 cannot poll ("?" starts a binding's conditions, so it never gets that far).                                                                                          |
| [`CASE_INSENSITIVE_REF_CHANNELS`](#liaise.subjects.CASE_INSENSITIVE_REF_CHANNELS) | Channels whose conversation references ignore case, so their bindings load lower-cased (see [`normalize_binding()`](#liaise.subjects.normalize_binding)).                                                               |
| [`MERGE_MODES`](#liaise.subjects.MERGE_MODES)                   | `off` (liaise reviews and labels, and nobody merges through it) or `squash` (liaise squash-merges an approved pull request once its checks are green and the veto window has passed).                                            |
| [`DFLT_REQUIRE_CHECKS`](#liaise.subjects.DFLT_REQUIRE_CHECKS)           | Whether a merge waits for the pull request's checks to pass (`review.require_checks`).                                                                                                                                           |
| [`DFLT_VETO_MINUTES`](#liaise.subjects.DFLT_VETO_MINUTES)             | the window in which a person can push, or set the hold label, and stop it.                                                                                                                                                       |
| [`DFLT_MAX_DIFF_LINES`](#liaise.subjects.DFLT_MAX_DIFF_LINES)           | The most lines of diff a review run is handed (`review.max_diff_lines`); a larger pull request gets `changes` and a request to split it, with no run.                                                                            |
| [`DFLT_RUN_TESTS`](#liaise.subjects.DFLT_RUN_TESTS)                | off, since a partner's code would then run with the owner's credentials and checkout.                                                                                                                                            |
| [`HOLD_LABEL_SUFFIX`](#liaise.subjects.HOLD_LABEL_SUFFIX)             | The suffix of the label a person sets on a pull request to keep liaise from merging it (`<label_prefix>hold`; see [`liaise.projection.hold_label()`](liaise.projection.html.md#liaise.projection.hold_label)). |
| [`REVIEW_AUTHOR_PERMISSION`](#liaise.subjects.REVIEW_AUTHOR_PERMISSION)      | The permission whose holders' pull requests are reviewed when `review.authors` is not set: a pull request is a request for work to land.                                                                                         |
| [`GITHUB_CHANNEL`](#liaise.subjects.GITHUB_CHANNEL)                | The channel whose handles name a pull request's author.                                                                                                                                                                          |
| [`DFLT_WAITING_LABEL`](#liaise.subjects.DFLT_WAITING_LABEL)            | Each person's waiting label when a subject sets `policy.waiting_labels = true`.                                                                                                                                                  |
| [`UNBOUND_SLUG`](#liaise.subjects.UNBOUND_SLUG)                  | The slug of [`unbound_subject()`](#liaise.subjects.unbound_subject).                                                                                                                                                  |

### Functions

| [`address_key`](#liaise.subjects.address_key)(address)                    | How two channel addresses compare: without regard to case.                                                                   |
|------------------------------------------------------------------------------------------|------------------------------------------------------------------------------------------------------------------------------|
| [`check_bindings`](#liaise.subjects.check_bindings)(subject, \*[, registry]) | What would make one of `subject`'s bindings never match; empty when nothing would.                                           |
| [`load_subject`](#liaise.subjects.load_subject)(path)                      | Load and resolve one subject file into a [`Subject`](#liaise.subjects.Subject), its slug the file's stem. |
| [`load_subjects`](#liaise.subjects.load_subjects)([root])                   | Every subject under `<root>/subjects/*.toml`, keyed by slug, in slug order.                                                  |
| [`normalize_binding`](#liaise.subjects.normalize_binding)(binding)              | `binding` as a subject keeps it: on a GitHub channel, its channel and conversation lower-cased.                              |
| [`poll_ref`](#liaise.subjects.poll_ref)(binding)                       | The conversation `binding` is polled on, or None when v0.1 cannot poll it.                                                   |
| [`ref_key`](#liaise.subjects.ref_key)(ref)                            | How two polled conversations compare: without regard to case, as their cursors do.                                           |
| [`subject_for_ref`](#liaise.subjects.subject_for_ref)(subjects, ref)          | The subject whose bindings take in `ref`, the conversation a message outside a case goes to.                                 |
| [`unbound_subject`](#liaise.subjects.unbound_subject)()                       | The subject a reference no subject binds is judged under, where one must be (`liaise vet`).                                  |

### Classes

| [`BudgetPolicy`](#liaise.subjects.BudgetPolicy)([concurrent, timeout_minutes, ...])   | Limits on a subject's runs.                                                                                                                                   |
|-----------------------------------------------------------------------------------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------|
| [`Delivery`](#liaise.subjects.Delivery)([kind, per, command])                     | How finished work reaches the partner.                                                                                                                        |
| [`Policy`](#liaise.subjects.Policy)(people, roles[, default_reply_mode, ...])   | Who is who on a subject, what each may do, and how liaise answers them.                                                                                       |
| [`ProcessorConfig`](#liaise.subjects.ProcessorConfig)([permission_mode])                 | How the subject's processor runs.                                                                                                                             |
| [`ReadinessPolicy`](#liaise.subjects.ReadinessPolicy)([quiet_minutes, go_minutes, ...])  | When a case is ready to dispatch (see [`liaise.readiness`](liaise.readiness.html.md#module-liaise.readiness)).                             |
| [`ReviewPolicy`](#liaise.subjects.ReviewPolicy)([authors, repos, merge, ...])         | How a subject reviews the pull requests its partners open ([`liaise.review`](liaise.review.html.md#module-liaise.review)).              |
| [`Subject`](#liaise.subjects.Subject)(slug, bindings, policy[, ...])             | A resolved subject: `subjects/<slug>.toml` with every default applied.                                                                                        |
| [`TriageConfig`](#liaise.subjects.TriageConfig)([enabled, label_prefix, ...])         | Whether and how a subject triages the cases that become ready together ([`liaise.triage`](liaise.triage.html.md#module-liaise.triage)). |
| [`Workspace`](#liaise.subjects.Workspace)([kind, path])                            | Where a subject's runs do their work.                                                                                                                         |

### Exceptions

| [`NoSubjectBinding`](#liaise.subjects.NoSubjectBinding)   | No subject's bindings take in a reference (see [`subject_for_ref()`](#liaise.subjects.subject_for_ref)).   |
|---------------------------------------------------------------------|-----------------------------------------------------------------------------------------------------------------------|

### *class* liaise.subjects.BudgetPolicy(concurrent=1, timeout_minutes=60, max_turns=200, daily_dispatches=6)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

Limits on a subject’s runs. Mandatory, never unlimited.

### liaise.subjects.CASE_INSENSITIVE_REF_CHANNELS *= ('github',)*

Channels whose conversation references ignore case, so their bindings load lower-cased
(see [`normalize_binding()`](#liaise.subjects.normalize_binding)).

### liaise.subjects.DELIVERY_KINDS *= ('deploy', 'pr_only')*

`deploy` runs the delivery command; `pr_only` stops at a pull request.

### liaise.subjects.DELIVERY_PERS *= ('batch', 'issue')*

`batch` once per tick, for every case delivered in
it; `issue` for each case, right after that case’s outcomes.

* **Type:**
  When a `deploy` runs its command

### liaise.subjects.DFLT_DELAY_MINUTES *= None*

Minutes a `delay` verdict holds a message in the outbox before the tick sends it
(`policy.delay_minutes`; liaise #38); 0 sends it at once. Unset by default: the outbox
sends without a person, so a subject turns it on explicitly, and until then a `delay`
waits for the operator as a draft, as it did before the outbox existed.

### liaise.subjects.DFLT_DELAY_STALE_MINUTES *= 1440*

Minutes past its release after which a held message goes to the operator instead of out
(`policy.delay_stale_minutes`): nobody watched the window it relied on. 0 never lapses.

### liaise.subjects.DFLT_MAX_DIFF_LINES *= 4000*

The most lines of diff a review run is handed (`review.max_diff_lines`); a larger pull
request gets `changes` and a request to split it, with no run.

### liaise.subjects.DFLT_REQUIRE_CHECKS *= True*

Whether a merge waits for the pull request’s checks to pass (`review.require_checks`).

### liaise.subjects.DFLT_RUN_TESTS *= False*

off, since
a partner’s code would then run with the owner’s credentials and checkout.

* **Type:**
  Whether a review run may run the pull request’s code (`review.run_tests`)

### liaise.subjects.DFLT_SUBJECTS_SUBDIR *= 'subjects'*

Subject files live in this directory under the config root.

### liaise.subjects.DFLT_VETO_MINUTES *= 60*

the window in
which a person can push, or set the hold label, and stop it.

* **Type:**
  Minutes after an approval before liaise merges (`review.veto_minutes`)

### liaise.subjects.DFLT_WAITING_LABEL *= 'needs-{person}'*

Each person’s waiting label when a subject sets `policy.waiting_labels = true`.

### *class* liaise.subjects.Delivery(kind='deploy', per='batch', command='')

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

How finished work reaches the partner.

`deploy` runs `command` in the workspace: once per tick for every case delivered
in it (`per = "batch"`), or for each case right after its outcomes
(`per = "issue"`). Nothing tells the partner it is live without a run that
succeeded. `pr_only` stops at a pull request and runs nothing.

### liaise.subjects.GITHUB_CHANNEL *= 'github'*

The channel whose handles name a pull request’s author.

### liaise.subjects.GRADES *= ('forged', 'claimed', 'platform', 'domain', 'bound', 'crypto')*

Authenticity grades, weakest first, as correspond names them.

### liaise.subjects.HOLD_LABEL_SUFFIX *= 'hold'*

The suffix of the label a person sets on a pull request to keep liaise from merging it
(`<label_prefix>hold`; see [`liaise.projection.hold_label()`](liaise.projection.html.md#liaise.projection.hold_label)).

### liaise.subjects.MERGE_MODES *= ('off', 'squash')*

`off` (liaise reviews and labels, and
nobody merges through it) or `squash` (liaise squash-merges an approved pull request
once its checks are green and the veto window has passed).

* **Type:**
  What a `[review]` table may say `merge` is

### *exception* liaise.subjects.NoSubjectBinding

Bases: [`ValueError`](https://docs.python.org/3/builtins/exceptions.html#ValueError)

No subject’s bindings take in a reference (see [`subject_for_ref()`](#liaise.subjects.subject_for_ref)).

### *class* liaise.subjects.Policy(people, roles, default_reply_mode='draft', reply_modes=dict(), relays=(), claim_labels=dict(), notify=dict(), leak_terms=(), public_channels=('github', ), permissions=<factory>, grades=<factory>, readiness=ReadinessPolicy(), escalate=EscalateConfig(), budget=BudgetPolicy(), deployed_nudge_days=3, briefs=dict(), waiting_labels=dict(), tainted_runs='approve', link_allowlist=(), canary_terms=(), mode='enforce', delay_minutes=None, delay_stale_minutes=1440)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

Who is who on a subject, what each may do, and how liaise answers them.

> `people` maps a channel address (`github:pat`) to a person id and `roles` a
> person to a role. `permissions` maps a role to the permissions it grants, and
> `grades` a permission to the authenticity grades it accepts. `relays` are
> authors whose `claim_labels` (routing label to person) count as claims. See
> [`liaise.access`](liaise.access.html.md#module-liaise.access). `waiting_labels` (person to label) is the mirror of
> `claim_labels`: a label liaise writes on a case’s issues while the case waits on that
> person, where a claim label is one it reads (see [`liaise.projection`](liaise.projection.html.md#module-liaise.projection)).

> The outbound gate’s policy (liaise ADR 0002) reads four more: `tainted_runs`
> (`approve`, or `send` to waive the taint rule), `link_allowlist` (hosts a link
> may point at besides the channel’s own), `canary_terms` (terms planted in private
> context, never to be sent) and `mode` (`enforce`, or `shadow`, which enforces
> alike and is compared with liaise 0.1’s would-be answer by `liaise gate report`,
> liaise #39 and #51). `delay_minutes` turns the delay

outbox on (liaise #38): how long a `delay` verdict (an irreversible send to an
organisation-wide or public place) waits, cancellable, before the tick sends it; 0 sends
it at once, and None (the default) keeps it for the operator as a draft. A held
message the tick reaches more than `delay_stale_minutes` after its release goes to the
operator as a draft instead (0: never).
`leak_terms` are scanned for as

> a label no reader is cleared for; `public_channels` is still read, and decides
> nothing: the audience correspond computes does. Both go after one release.

#### briefs *: [Mapping](https://docs.python.org/3/library/typing.html#typing.Mapping)[[str](https://docs.python.org/3/builtins/stdtypes.html#str), [str](https://docs.python.org/3/builtins/stdtypes.html#str)]*

Person id to the brief a run on their case reads (see [`Subject.brief_for()`](#liaise.subjects.Subject.brief_for)).

#### deployed_nudge_days *: [int](https://docs.python.org/3/builtins/functions.html#int)* *= 3*

Days a `deployed` case may stay quiet before the partner is nudged, once.

#### waiting_labels *: [Mapping](https://docs.python.org/3/library/typing.html#typing.Mapping)[[str](https://docs.python.org/3/builtins/stdtypes.html#str), [str](https://docs.python.org/3/builtins/stdtypes.html#str)]*

Person id to the label a case’s issues carry while the case waits on them.

### *class* liaise.subjects.ProcessorConfig(permission_mode='auto')

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

How the subject’s processor runs.

### liaise.subjects.RECOMMENDED_DELAY_MINUTES *= 10*

The window a subject that turns the outbox on is advised to use (liaise ADR 0003).

### liaise.subjects.REF_WILDCARDS *= frozenset({'\*', '['})*

What makes a binding’s conversation part a glob, which v0.1 cannot poll (“?” starts
a binding’s conditions, so it never gets that far).

### liaise.subjects.REPLY_MODES *= ('direct', 'draft')*

`direct` posts replies to the conversation; `draft` holds them for the operator.

### liaise.subjects.REVIEW_AUTHOR_PERMISSION *= 'request_work'*

The permission whose holders’ pull requests are reviewed when `review.authors` is
not set: a pull request is a request for work to land.

### *class* liaise.subjects.ReadinessPolicy(quiet_minutes=10, go_minutes=2, markers=Markers())

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

When a case is ready to dispatch (see [`liaise.readiness`](liaise.readiness.html.md#module-liaise.readiness)).

### *class* liaise.subjects.ReviewPolicy(authors=(), repos=(), merge='off', require_checks=True, veto_minutes=60, brief='', max_diff_lines=4000, run_tests=False)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

How a subject reviews the pull requests its partners open ([`liaise.review`](liaise.review.html.md#module-liaise.review)).

`authors` are the GitHub logins whose pull requests are reviewed (compared without
regard to case); the loader fills it from the people whose role grants
[`REVIEW_AUTHOR_PERMISSION`](#liaise.subjects.REVIEW_AUTHOR_PERMISSION) when the table does not say. `repos` are
repositories reviewed besides the ones the subject binds, such as a public package’s.
`merge` is one of [`MERGE_MODES`](#liaise.subjects.MERGE_MODES). `require_checks` makes a merge wait for green
checks (a repository with no checks at all passes). `veto_minutes` is how long after
an approval a merge waits, and a new push or the hold label in that window stops it.
`brief` is the path of an extra brief the reviewer reads, if any. `max_diff_lines`
is the most diff a run is handed. `run_tests` lets the reviewer run the pull
request’s tests in a temporary worktree: off by default, because that runs a
partner’s code on the owner’s machine with the owner’s credentials (ADR 0004).

#### reviews(login)

Whether pull requests by the GitHub login `login` are reviewed.

* **Return type:**
  [`bool`](https://docs.python.org/3/builtins/functions.html#bool)

### *class* liaise.subjects.Subject(slug, bindings, policy, display_name='', workspace=Workspace(), brief='', verify='', delivery=Delivery(), label_prefix='liaise:', processor=ProcessorConfig(), source=None, active=True, review=None, triage=TriageConfig())

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

A resolved subject: `subjects/<slug>.toml` with every default applied.

#### accepts(permission, grade)

Whether `permission` may be used at authenticity `grade` on this subject.

* **Return type:**
  [`bool`](https://docs.python.org/3/builtins/functions.html#bool)

#### active *: [bool](https://docs.python.org/3/builtins/functions.html#bool)* *= True*

loaded, shown and used as gate context, but
no tick polls, starts, delivers, nudges or labels anything of it.

* **Type:**
  False for a subject declared but inert

#### brief_for(person)

The brief a run on `person`’s case reads: theirs, else the subject’s, else None.

`policy.briefs[person]` when set, else `brief`. An empty path counts as unset.

* **Return type:**
  [`Optional`](https://docs.python.org/3/library/typing.html#typing.Optional)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]

#### github_logins_of(person)

The GitHub logins `person` writes from, in file order, each once.

* **Return type:**
  [`tuple`](https://docs.python.org/3/builtins/stdtypes.html#tuple)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`...`](https://docs.python.org/3/builtins/constants.html#Ellipsis)]

#### notify_address_for(person, `*`, channels=None)

The best address to notify `person` at, or None when the policy has none.

That is the first of [`notify_addresses_for()`](#liaise.subjects.Subject.notify_addresses_for), which says how `channels`
filters.

* **Return type:**
  [`Optional`](https://docs.python.org/3/library/typing.html#typing.Optional)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]

#### notify_addresses_for(person, `*`, channels=None)

Every address `person` can be notified at on this subject, best first.

`policy.notify[person]` comes first when set, then each `policy.people`
address that maps to `person`, in file order, each once. A string with no
channel part (the `github` of `github:pat`) is not an address, so it is left
out. `channels`, one channel or several, keeps only the addresses on them, so a
GitHub mention is never handed a web-inbox user id.

* **Return type:**
  [`tuple`](https://docs.python.org/3/builtins/stdtypes.html#tuple)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`...`](https://docs.python.org/3/builtins/constants.html#Ellipsis)]

#### permissions_for(role)

The permissions `role` grants on this subject (none for an unknown role).

* **Return type:**
  [`tuple`](https://docs.python.org/3/builtins/stdtypes.html#tuple)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`...`](https://docs.python.org/3/builtins/constants.html#Ellipsis)]

#### person_for_login(login)

The person id a GitHub `login` resolves to through `policy.people`, or None.

* **Return type:**
  [`Optional`](https://docs.python.org/3/library/typing.html#typing.Optional)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]

#### reply_mode_for(person)

`direct` or `draft`: the person’s override, else the subject’s default.

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

#### review *: [Optional](https://docs.python.org/3/library/typing.html#typing.Optional)[[ReviewPolicy](#liaise.subjects.ReviewPolicy)]* *= None*

How the subject reviews its partners’ pull requests; None reviews none.

#### source *: [Optional](https://docs.python.org/3/library/typing.html#typing.Optional)[[str](https://docs.python.org/3/builtins/stdtypes.html#str)]* *= None*

The file this subject was loaded from, when it was.

#### triage *: [TriageConfig](#liaise.subjects.TriageConfig)*

Triage of the cases that become ready together (off unless `triage = true`).

### liaise.subjects.TAINTED_RUNS *= ('approve', 'send')*

`approve` (a run that read untrusted input needs
the operator for any audience wider than them) or `send` (the subject waives that).

* **Type:**
  What `policy.tainted_runs` may say

### *class* liaise.subjects.TriageConfig(enabled=False, label_prefix='', max_turns=3, ride_wait_states=('needs-partner', 'intake', 'working', 'paused'), ride_max_wait_days=7)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

Whether and how a subject triages the cases that become ready together ([`liaise.triage`](liaise.triage.html.md#module-liaise.triage)).

Off by default. `label_prefix` goes before the `kind:` / `size:` / `priority:`
labels; `max_turns` caps the triage call. A case found to duplicate an open case
rides with it (waits for it instead of running) while that case is in one of
`ride_wait_states`, and for at most `ride_max_wait_days`.

#### *property* ride_max_wait *: [timedelta](https://docs.python.org/3/library/datetime.html#datetime.timedelta)*

How long a riding case waits for its lead before it is started on its own.

### liaise.subjects.UNBOUND_SLUG *= '(unbound)'*

The slug of [`unbound_subject()`](#liaise.subjects.unbound_subject).

### liaise.subjects.WORKSPACE_KINDS *= ('shared',)*

Where a run works. v0.1 has one checkout, shared by the subject’s runs.

### *class* liaise.subjects.Workspace(kind='shared', path='')

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

Where a subject’s runs do their work.

### liaise.subjects.address_key(address)

How two channel addresses compare: without regard to case.

GitHub logins are case-insensitive, so `github:Pat` is `github:pat`.

```pycon
>>> address_key("github:Pat") == address_key("github:pat")
True
```

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### liaise.subjects.check_bindings(subject, `*`, registry=None)

What would make one of `subject`’s bindings never match; empty when nothing would.

Runs `correspond.check_binding()` on each binding, which reports a pattern with
no channel, an unknown channel, or a condition on a field that channel’s messages
never carry. `registry` is correspond’s channel registry (its default when None).
Each problem names the subject’s file and the binding.

* **Return type:**
  [`list`](https://docs.python.org/3/builtins/stdtypes.html#list)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]

### liaise.subjects.load_subject(path)

Load and resolve one subject file into a [`Subject`](#liaise.subjects.Subject), its slug the file’s stem.

Each binding is kept as [`normalize_binding()`](#liaise.subjects.normalize_binding) gives it. Raises
[`ConfigError`](liaise.config.html.md#liaise.config.ConfigError) naming the file and the fix for a missing file,
invalid TOML, a missing `bindings`, `policy.people` or `policy.roles`, an
`active` that is not true or false, and any value outside its vocabulary (workspace
and delivery kinds, `delivery.per`, reply modes, permissions, grades, roles).

* **Return type:**
  [`Subject`](#liaise.subjects.Subject)

### liaise.subjects.load_subjects(root=None)

Every subject under `<root>/subjects/*.toml`, keyed by slug, in slug order.

`root` defaults to `~/.config/liaise`. No `subjects` directory means no subjects.
Raises [`ConfigError`](liaise.config.html.md#liaise.config.ConfigError) for a file that does not load, and, naming
both files, for two subjects whose bindings are polled on the same conversation.

* **Return type:**
  [`dict`](https://docs.python.org/3/builtins/stdtypes.html#dict)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str), [`Subject`](#liaise.subjects.Subject)]

### liaise.subjects.normalize_binding(binding)

`binding` as a subject keeps it: on a GitHub channel, its channel and conversation lower-cased.

GitHub references ignore case, but correspond’s `binding_matches` compares a binding’s
conversation case-sensitively with the lower-cased reference its GitHub adapter gives a
message, so `github:Example/App` would match nothing. The `?conditions` stay as
written, and a binding on any other channel is returned unchanged.

```pycon
>>> normalize_binding("github:Example/App?labels=partner:Pat")
'github:example/app?labels=partner:Pat'
>>> normalize_binding("webinbox:Example-Site")
'webinbox:Example-Site'
```

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### liaise.subjects.poll_ref(binding)

The conversation `binding` is polled on, or None when v0.1 cannot poll it.

That is the binding without its `?conditions`. A conversation part holding a
wildcard is a glob, not a conversation, so it gives None.

```pycon
>>> poll_ref("github:example/app?labels=partner:pat")
'github:example/app'
>>> poll_ref("github:example/*") is None
True
```

* **Return type:**
  [`Optional`](https://docs.python.org/3/library/typing.html#typing.Optional)[[`str`](https://docs.python.org/3/builtins/stdtypes.html#str)]

### liaise.subjects.ref_key(ref)

How two polled conversations compare: without regard to case, as their cursors do.

correspond keys a cursor on the reference its adapter normalizes. GitHub’s lower-cases
it, and a web inbox’s site names are lower-case, so `github:Example/App` is polled
on the cursor of `github:example/app`.

```pycon
>>> ref_key("github:Example/App") == ref_key("github:example/app")
True
```

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### liaise.subjects.subject_for_ref(subjects, ref)

The subject whose bindings take in `ref`, the conversation a message outside a case goes to.

A binding takes in the conversation it polls and, on GitHub, every issue of a repository
it binds, so `github:example/app#12` is the subject’s that binds
`github:example/app`. Conversations compare as [`ref_key()`](#liaise.subjects.ref_key) says. A binding’s
`?conditions` are not consulted, since they sort what comes in, not where a message
may go, and a wildcard binding polls nothing, so it takes in nothing (see
[`poll_ref()`](#liaise.subjects.poll_ref)). When two subjects take `ref` in, the one whose binding names it most
closely wins: an issue’s own binding over its repository’s.

No caller may choose another subject: the subject’s policy is what the gate judges a
message by, so a message goes only where its subject binds.

```pycon
>>> heron = Subject("heron", ("github:example/heron?labels=partner:pat",),
...     Policy(people={}, roles={}))
>>> subject_for_ref({"heron": heron}, "github:Example/Heron#12").slug
'heron'
```

Raises [`NoSubjectBinding`](#liaise.subjects.NoSubjectBinding) (a `ValueError`) naming the subjects there are when
none takes `ref` in, and `ValueError` naming each when several name it equally
closely.

* **Return type:**
  [`Subject`](#liaise.subjects.Subject)

### liaise.subjects.unbound_subject()

The subject a reference no subject binds is judged under, where one must be (`liaise vet`).

It is what a subject file with nothing but `[policy]`, `people = {}` and
`roles = {}` loads to: nobody known, `direct` reply mode, the taint rule in force,
`enforce` mode. It binds nothing and is inert, so nothing ever polls it.

```pycon
>>> subject = unbound_subject()
>>> subject.slug, subject.bindings, subject.policy.tainted_runs, subject.active
('(unbound)', (), 'approve', False)
```

* **Return type:**
  [`Subject`](#liaise.subjects.Subject)
