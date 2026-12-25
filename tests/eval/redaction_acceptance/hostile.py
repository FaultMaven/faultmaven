"""Hostile shapes: texts whose cost must grow with their length alone, found by
the reviews of the pattern grammar the finder replaced. ``bounds`` times the
finder over each, beside the shapes of its own readers. A table maps a name to
``(build, small, …)`` or to ``build`` alone: ``build(n)`` is the text."""

import json

#: How deep a secret in JSON strings is nested below.
_LEVELS = 4

#: A secret held in JSON strings ``_LEVELS`` deep, and one level past.
_FOUR_DEEP = json.dumps({"password": "a b"})
for _ in range(_LEVELS):
    _FOUR_DEEP = json.dumps({"log": _FOUR_DEEP})
_PAST_THE_LEVELS = json.dumps({"log": _FOUR_DEEP})


def _nested(text: str) -> str:
    """``text`` as a JSON string ``_LEVELS`` deep."""
    for _ in range(_LEVELS):
        text = json.dumps({"log": text})
    return text


def _u_spelled_step_over(n: int) -> str:
    """A `\\u`-spelled client's exempt `-p` words in a JSON string (#3355)."""
    text = json.dumps({"cmd": "mysql " + "-p3306 " * n + '-pS "q"'})
    return text.replace("mysql", "\\u006dysql")


#: Each shape, the smallest size tried, and how many times the helper may move
#: its window up (it reads 1x, 8x and 64x the size, then 8x more per
#: escalation, if those cannot decide). A shape's last window cannot move up,
#: and a call refused on one undecided reading of it has no other window to go
#: to. An undecided window is therefore measured again at the same sizes, twice
#: at most, before the call moves up or is refused (``undecided_repeats``; the
#: helper repeats at every window, the first included, so a call takes up to
#: six readings where it took two). A repeat turns only an undecided reading
#: into a verdict. A runner whose fixed cost is higher than a development box's
#: sends the shapes nearest the gate to the last window every time (#3327).
_H1980 = {
    # R2: a BEGIN line, then one long line of spaces: the old body split the
    # spaces between two `[ \t]*`.
    "pem-spaces-line": (
        lambda n: "-----BEGIN PRIVATE KEY-----\n" + " " * n + "!",
        512,
        1,
    ),
    # BEGIN after BEGIN with no END: a lazy body ran to the end every time.
    "pem-begins-without-end": (
        lambda n: "-----BEGIN PRIVATE KEY-----\nAAAA\n" * n,
        16,
        1,
    ),
    # A run of schemes with no `@`: `\S+@` rescanned the run from each one.
    "dburl-run-without-at": (lambda n: "postgresql://h/" * n, 32, 1),
    # `eyJ` after `eyJ` with no `.`: each was a start that read the run.
    "jwt-run-without-dot": (lambda n: "eyJ" * n, 128, 1),
    # `sk-` after `sk-` with no digit: the digit lookahead read the run.
    "sk-run-without-digit": (lambda n: "sk-" * n, 128, 1),
    # One line holding every span: a per-span read back to the line's start
    # at Python or allocation speed. The C-speed newline search per span is
    # too cheap to show as growth here: `test_the_line_bounds_read_the_text_once`.
    "one-line-of-spans": (lambda n: "password: x " * n, 320, 0),
    # Escaped newlines in one JSON string.
    "json-escaped-keys": (lambda n: '{"m":"' + "\\npassword: x" * n + '"}', 32, 1),
    # R4: `key:` lines whose next line is no continuation, each a line start
    # the line patterns try; then real continuations, each one a value.
    "colon-prompts": (lambda n: "Enter password:\nERROR 1045 x\n" * n, 64, 1),
    "yaml-continuations": (lambda n: "  password:\n    Tr0ub4dor&3\n" * n, 64, 1),
    # One line of `key: ` with the newline only at its end: the line start's
    # lazy prefix reads the line once.
    "one-line-of-colon-keys": (lambda n: "token: " * n + "\n  x", 128, 1),
    # Glued detections across masked rounds.
    "ip-akia-chain": (
        lambda n: "".join(f"10.0.{i % 250}.1AKIAABCDEFGHIJKLMNO1" for i in range(n)),
        16,
        1,
    ),
    # #2025: YAML blocks, each a key line and a body the match consumes; one
    # body of n lines; indicators with no body (each line a try that fails
    # at once); one line of commented indicators, which the atomic key line
    # commits on at the first (a lazy prefix re-read the comment per key);
    # blank runs a body does not take.
    "block-bodies": (lambda n: "password: |\n  Tr0ub4dor&3\n  line2\n" * n, 64, 1),
    "block-one-body": (lambda n: "token: |\n" + "  line of the body\n" * n, 64, 1),
    "block-empty-indicators": (lambda n: "secret: >-\n" * n, 64, 1),
    "block-comment-keys": (lambda n: "password: | # " * n + "\nnext: 1\n", 128, 1),
    "block-blank-runs": (
        lambda n: ("password: |\n  x" + "\n" * 8 + "y: 1\n") * n,
        32,
        1,
    ),
    # #2025 (A4): command names read as flags and dropped, each a scan that
    # resumes one past the dropped match; behind an `İ` too, which the trigger
    # view reads as `i`.
    "flag-command-names": (
        lambda n: "aws ecr get-login-password --region us-east-1 " * n,
        64,
        1,
    ),
    "flag-command-names-dotted-i": (
        lambda n: "İ " + "x-password --password " * n,
        64,
        1,
    ),
    # #2012 review: a flag glued after punctuation, each word walked back once;
    # tagged and anchored blocks; `: !` glued again and again, where a node
    # property read to the next blank would re-read the run per `:`; GitLab
    # prefixes glued into one run, and short ones.
    "flag-glued-punctuation": (
        lambda n: 'x="--password a" ;--token b (--secret c) ' * n,
        64,
        1,
    ),
    "block-tagged-bodies": (
        lambda n: "password: !!binary &a |\n  Tr0ub4dor&3\n  line2\n" * n,
        64,
        1,
    ),
    "block-tag-colons": (lambda n: "password " + ":!" * n + "\n  v\n", 256, 1),
    "gitlab-run": (lambda n: "glpat-" * n, 128, 1),
    "gitlab-short-tokens": (lambda n: "glpat-0123456789abcdefghi " * n, 64, 1),
    # #3175: clients with no `-p`, each an attempt that reads its command's
    # words; without the stop at the next client, each read the rest of the
    # line. Inside quotes too: an escaped quote, or one quote holding clients.
    "mysql-clients": (lambda n: "mysql " * n, 64, 1),
    "mysql-flag-words": (lambda n: "mysql -u x " * n, 64, 1),
    "mysql-plain-words": (lambda n: "mysql a b c d " * n, 32, 1),
    "mysql-path-clients": (lambda n: "/x/mysql " * n, 64, 1),
    "mysql-open-quotes": (lambda n: "mysql 'a " * n, 64, 1),
    "mysql-escaped-quotes": (lambda n: 'mysql \\"a ' * n, 64, 1),
    "mysql-clients-in-quotes": (lambda n: 'mysql "' + 'a mysql b\\" ' * n, 32, 1),
    # The #3183 review: an escaped character read past a client after `\`;
    # every value read, one link after another; clients after a plain key.
    "mysql-escaped-clients": (lambda n: '\\mysql \\"' * n, 64, 1),
    "mariadb-escaped-clients": (lambda n: '\\mariadb \\"' * n, 64, 1),
    "exe-escaped-clients": (lambda n: '\\MYSQL.EXE \\"' * n, 64, 1),
    "mysql-escaped-clients-dotted-i": (lambda n: "İ " + '\\mysql \\"' * n, 64, 1),
    "mysql-chained-values": (lambda n: "mysql " + "-pA " * n, 64, 1),
    "mysql-key-clients": (lambda n: "a=mysql " * n, 64, 1),
    # The #3183 delta: a client inside a value a chain read starts no chain
    # of its own over the same text.
    "mysql-clients-in-values": (lambda n: "mysql" + " -p/mysql" * n, 64, 1),
    "mysql-clients-in-quoted-values": (lambda n: "mysql" + ' -p"x mysql"' * n, 64, 1),
    # A value ends before a separator glued to the next client: each separator
    # looks one character ahead, so a run of them is read once.
    "mysql-separated-clients": (lambda n: "mysql -pA" + ";mysql -pA" * n, 64, 1),
    "mysql-separator-run": (lambda n: "mysql -pa" + "&" * n + "b", 512, 1),
    # #3355: glued `-p` words the judge exempts, each stepped over by the open
    # reading to the value after them; behind `İ`; a `\u`-spelled client in a
    # JSON string, and that string wrapped once more behind `İ`.
    "mysql-exempt-step-over": (lambda n: "mysql " + "-p3306 " * n + "-pS", 32, 1),
    "mysql-exempt-step-over-unmapped": (
        lambda n: "İ mysql " + "-p3306 " * n + "-pS",
        32,
        1,
    ),
    "mysql-exempt-step-over-escaped": (lambda n: _u_spelled_step_over(n), 32, 1),
    # #3480: the list analogues, each element stepped over, and a mixed run
    # ending in a quote nothing pairs.
    "mysql-list-exempt-step-over-dq": (
        lambda n: '["mysql", ' + '"-p3306", ' * n + '"-pS"]',
        32,
        1,
    ),
    "mysql-list-exempt-step-over-sq": (
        lambda n: "['mysql', " + "'-p3306', " * n + "'-pS']",
        32,
        1,
    ),
    "mysql-list-exempt-step-over-bare": (
        lambda n: "[mysql, " + "-p3306, " * n + "-pS]",
        32,
        1,
    ),
    "mysql-list-exempt-step-over-mixed": (
        lambda n: "[mysql, " + "\"-p3306\", -p3306, '-p$(cat /x)', " * n + '"-pS, -pT]',
        32,
        1,
    ),
    # #3355 step C: references with a glued tail read by the open reading,
    # unclosed openings, a tail to a quote, and template references.
    "mysql-reference-tails": (lambda n: "mysql " + "-p$(cat /x)S " * n, 32, 1),
    "mysql-unclosed-references": (lambda n: "mysql " + "-p$(cat " * n, 32, 1),
    "mysql-reference-long-tail": (
        lambda n: "mysql -p$(cat /x)" + "S" * n + '"',
        512,
        1,
    ),
    "mysql-template-tails": (lambda n: "mysql " + "-p{{ a }}b " * n, 32, 1),
    "mysql-exempt-step-over-escaped-unmapped": (
        lambda n: "İ " + json.dumps({"log": _u_spelled_step_over(n)}),
        32,
        1,
    ),
    # #3180: a client's list of other elements; clients, by path too, each an
    # attempt that stops at the next; quoted clients that are no element; a
    # chain of values; open quotes in values.
    "mysql-list-elements": (lambda n: '["mysql", ' + '"-u", ' * n + '"x"]', 64, 1),
    "mysql-list-clients": (lambda n: '"mysql", ' * n, 64, 1),
    "mysql-flow-clients": (lambda n: "mysql, " * n, 64, 1),
    "mysql-list-path-clients": (lambda n: '"/x/mysql", ' * n, 64, 1),
    "mysql-list-escaped-quotes": (lambda n: '"mysql \\"a", ' * n, 64, 1),
    "mysql-list-chained-values": (lambda n: '["mysql", ' + '"-pa", ' * n, 64, 1),
    "mysql-value-open-quotes": (lambda n: "mysql -pa'b \"c " * n, 64, 1),
    # The review of #3189: quoted exempt words read past, open spaced
    # expressions in quoted arguments, quoted parts across blanks, a list of
    # placeholders before a value.
    "mysql-quoted-exempt-words": (lambda n: "mysql" + ' "-p$(x)"' * n, 64, 1),
    "mysql-open-spaced-args": (lambda n: 'mysql "-p$( ' * n, 64, 1),
    "mysql-value-quoted-parts": (lambda n: "mysql -pa'b c'" * n, 64, 1),
    "mysql-list-placeholders": (lambda n: '["mysql", ' + '"-p<X>", ' * n, 64, 1),
    # The #3189 delta: words that go on after a quoted argument, redirections
    # glued to one, open `\"` parts, exempt paired expressions in a list.
    "mysql-args-glued-words": (lambda n: 'mysql "-pA","x"' * n, 64, 1),
    "mysql-args-redirections": (lambda n: 'mysql "-pA"<x ' * n, 64, 1),
    "mysql-open-escaped-parts": (lambda n: 'mysql -pa\\"b ' * n, 64, 1),
    "mysql-list-paired-refs": (
        lambda n: '["mysql", ' + '"-p$(x)", "-p{{y}}", ' * n,
        64,
        1,
    ),
    # #3484: the open reading's join, its spans whole: a value both readings
    # read on each line; on one line, n + 1 values it settles apart (main
    # merged them two by two).
    "join-tails-lines": (lambda n: 'mysql -p3306 [mysql, "-pS3cret"]"\n' * n, 32, 1),
    "join-values-one-line": (
        lambda n: "mysql -p3306 " + '[mysql, -px"]" ' * n + '[mysql, "-pTwo9"]"',
        32,
        1,
    ),
    # #3274: the sibling name/value pairs: a long env list; `name:` lines and
    # `"name"` members with no `value` after them; many pairs on one line; a
    # JSON-escaped value holding triggers; a long block value.
    "pairs-env-list": (
        lambda n: "env:\n" + "- name: DB_PASSWORD\n  value: x\n" * n,
        64,
        1,
    ),
    "pairs-names-only": (lambda n: "- name: password\n" * n + "value: x", 64, 1),
    "pairs-json-names-only": (
        lambda n: '{"name": "password", ' * n + '"value": 1}',
        64,
        1,
    ),
    "pairs-one-line": (
        lambda n: "[" + '{"name": "password", "value": "x y"}, ' * n,
        64,
        1,
    ),
    "pairs-escaped-triggers": (
        lambda n: json.dumps(
            {"log": '{"name": "API_KEY", "value": "token=a pwd: b"} ' * n}
        ),
        16,
        1,
    ),
    "pairs-block-value": (
        lambda n: "- name: password\n  value: |\n" + "    a b\n" * n,
        64,
        1,
    ),
    # A line of pairs whose values the main reading does not read: the touch
    # check reads each character once. A slice compare per pair (6882aff40)
    # passes below ~0.5 MB, where its quadratic term is still small, so this
    # row starts at 17 KB and reaches ~1.1 MB, and its window does not move up.
    "pairs-compact-empty-values": (
        lambda n: "[" + '{"name":"DB_PASSWORD","value":""},' * n + "]",
        512,
        0,
    ),
    # #3180: the lists over lines (``_list_regions``).
    "list-block-items": (lambda n: "- mysql\n" + "- -pA\n" * n, 64, 1),
    "list-block-masked-items": (
        lambda n: "- mysql\n" + "- 10.0.0.5\n- -pA\n" * n,
        32,
        1,
    ),
    "list-array-items": (
        lambda n: '"Cmd": [\n "mysql",\n' + ' "-pA",\n' * n + "]",
        64,
        1,
    ),
    "list-many-lists": (lambda n: "- mysql\n- -pA\n\n" * n, 32, 1),
    "list-client-items": (lambda n: "- mysql\n" * n, 64, 1),
    "list-unopened-strings": (lambda n: '"mysql",\n' * n, 64, 1),
    "list-unclosed-arrays": (lambda n: '[\n"mysql",\n' * n, 64, 1),
    "list-item-blank-run": (lambda n: "- mysql" + " " * n + "x\n- -pA\n", 512, 1),
    "list-brackets-in-strings": (lambda n: '"mysql", ' + '"[", ' * n + '\n"x"]', 64, 1),
    # #3201: suffixes after a secret word. One unbroken run of keywords past
    # the cap, with a separator and without; repeated keywords in one key;
    # digit and camel runs; a run every segmentation of which ends in a
    # descriptive segment but one; refused keys on one line, read by the line
    # and block patterns; suffixed keys glued with no blank, spaced, or nested
    # in one value; and the two phases over a span main reads in a round.
    "suffix-keyword-run": (lambda n: "secret_" * n + "=x", 128, 1),
    "suffix-keyword-run-unread": (lambda n: "secret_" * n + " x", 128, 1),
    "suffix-repeated-keywords": (
        lambda n: "password_password_password: x\n" * n,
        64,
        1,
    ),
    "suffix-digit-runs": (lambda n: ("password" + "9" * 40 + "=x ") * n, 64, 1),
    "suffix-camel-runs": (lambda n: ("secret" + "Ab" * 30 + ": x ") * n, 64, 1),
    "suffix-segmentation": (lambda n: ("secret" + "1a" * 36 + " ") * n, 64, 1),
    "suffix-refused-keys-line": (lambda n: "secretIdTtl: 1h " * n + "\n  x", 64, 1),
    "suffix-refused-keys-block": (lambda n: "secretIdTtl: | " * n + "\n  x\n", 64, 1),
    "suffix-glued-keys": (lambda n: "password_x=" * n, 64, 1),
    "suffix-spaced-keys": (lambda n: "password_x=password_x " * n, 64, 1),
    "suffix-next-keys-spaced": (lambda n: "token_2: token: x " * n, 64, 1),
    "suffix-inner-keys": (lambda n: "password_x=" + "apassword=" * n, 64, 1),
    "suffix-long-value": (lambda n: "password_x=" + "pass" * n, 128, 1),
    "suffix-two-phases": (lambda n: "password2=10.0.0.5mysql -phunter2 " * n, 32, 1),
    # #3212: the decoded reading. An unterminated literal of `\"` runs; many
    # short literals and one long one, all read in one pass; nesting past the
    # levels read, and a secret at the deepest level read; one run of
    # backslashes.
    "decoded-open-literal": (lambda n: '{"log":"password=' + '\\"a' * n, 64, 1),
    "decoded-short-literals": (
        lambda n: '{"k":"{\\"password\\":\\"x\\"}"} ' * n,
        16,
        1,
    ),
    "decoded-long-literal": (
        lambda n: '{"log":"' + '\\"token\\": \\"x y\\", ' * n + '"}',
        16,
        1,
    ),
    "decoded-deep-nesting": (lambda n: (_PAST_THE_LEVELS + "\n") * n, 2, 1),
    "decoded-four-deep-secret": (lambda n: (_FOUR_DEEP + "\n") * n, 4, 1),
    "decoded-backslash-run": (lambda n: '"password=' + "\\" * n + '"x\\"', 512, 1),
    # #3229: one view per text, each span blanked before the last trigger in
    # it: a keyed CSV, trigger cells and keyed cells in one value, a chain.
    "swallowed-keyed-csv": (lambda n: "password=" + "ab12," * n + " ok", 64, 1),
    "swallowed-trigger-cells": (lambda n: "password=" + "token," * n + " ok", 32, 1),
    "swallowed-keyed-cells": (lambda n: "password=" + "token:x," * n + " ok", 32, 1),
    "swallowed-glued-chain": (lambda n: "password=abc" + ",token: abc" * n, 32, 1),
    # #3311: a key starting a value on each line, each line in the second view.
    "swallowed-key-starting-each-line": (lambda n: "pwd=pwd:x\n" * n, 32, 1),
    # #3229: the same view at each decoded level: a glued chain of quoted keys
    # four levels deep, and a second trigger written only with a ``\\u`` escape.
    "decoded-swallowed-four-deep-chain": (
        lambda n: _nested("password=a" + ',"token": "b"' * n),
        4,
        1,
    ),
    # #3355: a round's cut decoded values settle after its others: one line
    # of many, many lines of five.
    "decoded-staged-one-line": (
        lambda n: "mysql " + 'secret\\": ;x -p\\\\\\"correct horse\\ndb\\" ' * n,
        16,
        1,
    ),
    "decoded-staged-lines-of-five": (
        lambda n: ("mysql " + 'secret\\": ;x -p\\"a ' * 5 + "\n") * n,
        8,
        1,
    ),
    # #3355: a cut value beside another in every copy (``mysql`` in each, so
    # each literal reads one), so a round splits n late from n others.
    "decoded-late-one-line": (
        lambda n: ("mysql " + "\\\"secret\\\": ;x -p'correct horse\\ndb' ") * n,
        16,
        1,
    ),
    "decoded-only-second-trigger": (
        lambda n: '{"log":"token=a' + ',\\"p\\u0061ssword\\": \\"b\\"' * n + '"}',
        16,
        1,
    ),
    # #3355: a client glued to a quote and `<` or `>` starts an attempt that
    # ``_N`` does not stop at, so each one read the rest of the line from
    # each hit. With values; ending in an exempt port;
    # an unclosed quote; a continuation; in a JSON string.
    "client-redirect-starts": (lambda n: 'mysql"<x ' * n, 32, 1),
    "client-redirect-starts-and-values": (lambda n: 'mysql"<x -p"Q r" ' * n, 16, 1),
    "client-redirect-starts-then-a-port": (lambda n: 'mysql"<x ' * n + "-p3306", 32, 1),
    "client-redirect-starts-unclosed": (lambda n: "mysql'<x \"a " * n, 32, 1),
    "client-redirect-starts-continued": (
        lambda n: 'mysql"<x ' * n + "\\\n" + "a " * n,
        32,
        1,
    ),
    "client-redirect-starts-json": (
        lambda n: '{"log":"' + 'mysql\\"<x ' * n + '"}',
        32,
        1,
    ),
    # #3272: the one extent capture and its judge. Keys that each open a list
    # or a quote that never closes; a list of escaped or unclosed quotes; a
    # long exempt list and a long read one, each judged element by element;
    # a run of closers after a quoted value; a list whose elements are keys.
    "extent-unclosed-lists": (lambda n: "password: [a " * n, 64, 1),
    "extent-unclosed-quotes": (lambda n: 'password: "x ' * n, 64, 1),
    "extent-list-escaped-quotes": (lambda n: "password: [" + '"\\' * n, 128, 1),
    "extent-list-unclosed-quotes": (lambda n: "password: [" + '"a,' * n, 128, 1),
    "extent-exempt-list": (lambda n: "password: [" + "<a>," * n + "]", 128, 1),
    "extent-read-list": (lambda n: "password: [" + "a," * n + "]", 128, 1),
    "extent-closer-run": (lambda n: 'password: "a"' + "]" * n + "x", 256, 1),
    "extent-list-of-keys": (lambda n: "password: [" + "token: a, " * n + "]", 32, 1),
    # Keys that each open a list whose quoted element never closes on the
    # line: an attempt stops at the next `[`, so the line is read once.
    "extent-keys-escaped-lists": (lambda n: 'token: [\\"' * n, 64, 1),
    "extent-keys-quoted-lists": (
        lambda n: "password: [" + 'x, password: ["a\\"' * n,
        64,
        1,
    ),
    "extent-keys-single-quoted-lists": (
        lambda n: "password: [" + "x, password: ['a" * n,
        64,
        1,
    ),
    # #3311's second view: a key starting each line's value, each line then a
    # shape the view would read again (lists, keys, YAML block indicators that
    # a comment or a node property follows), plain and under a key header.
    **{
        f"second-view-{name}{'-under-a-header' if header else ''}": (
            (lambda line, header: lambda n: header + line * n)(line, header),
            32,
            1,
        )
        for name, line in (
            ("block-key-lists", "pwd=pwd: token: - password: |{ password: | #\n"),
            ("block-node-property", "pwd=pwd: token: - password: |{ password: &a |\n"),
            ("glued-flag-block", "pwd=pwd:  {://-pA passtoken: >- #\n"),
            ("list-then-block", "pwd=pwd: [a token=b token: >- #\n"),
            ("suffixed-block", "pwd=pwd: apitoken: >-\n"),
            ("tab-keys", "\tpassword: token: <pwd=pwd: } token: \n"),
            ("list-lines", "pwd=pwd: [a, token: [b\n"),
        )
        for header in ("", "-----BEGIN PRIVATE KEY-----\n")
    },
}

_H3174 = {
    "stripe-prefix-run": lambda n: "sk_live_" * n,
    "stripe-long-body": lambda n: "x sk_test_" + "a" * n,
    "stripe-webhook-run": lambda n: "whsec_whsec_" * n,
    "sendgrid-dot-run": lambda n: "SG." * n,
    "sendgrid-part-run": lambda n: "SG.a" * n,
    "sendgrid-long-part": lambda n: "SG." + "a" * n + ".b",
    "square-prefix-run": lambda n: "sq0atp-sq0csp-" * n,
    "azure-key-run": lambda n: "AccountKey=" * n,
    "azure-long-value": lambda n: "AccountKey=" + "A" * n,
    "azure-sas-run": lambda n: "SharedAccessKey=" + "SharedAccessKey=A" * n,
    "discord-id-run": lambda n: "discord.com/api/webhooks/" + "1" * n,
    "discord-hook-run": lambda n: "discord.com/api/webhooks/1/" * n,
    "whsec-base64-run": lambda n: "whsec_" + "a+/" * n + "===",
    "whsec-joined-run": lambda n: "whsec_" + "a" * 20 + "/whsec_" * n,
    # Each 19-character body is read only once the next is masked: a chain
    # of masked rounds, cut at the round cap.
    "whsec-round-chain": lambda n: ("whsec_" + "a" * 19 + "/") * n
    + "whsec_"
    + "a" * 20,
}

_H3303 = {
    "escaped-backslash-run": lambda n: "postgres://" + ":\\" * n,
    "slash-password-run": lambda n: "https://u:" + "a/" * n + "x",
    "at-run": lambda n: "postgres://u:" + "p@" * n,
    "separator-run": lambda n: "a://" * n,
    "user-colon-run": lambda n: "https://" + "u:" * n + "@",
    "port-reference-run": lambda n: "http://h:" + "${P}" * n + "/@x",
}

_H3291 = {
    "glue-run": lambda n: "+.-" * n + " h://u:p@h",
    "glued-letters": lambda n: "-a" * n + " h://u:p@h",
    "escaped-separator-run": lambda n: "x:\\/\\/u:p@" * n,
    "escaped-boundary-glue": lambda n: "%0A-" * n + " h://u:p@h",
    "escaped-scheme-run": lambda n: "\\na:\\/\\/u:p" * n,
    # The #3291 review's: each start must stop at the next.
    "escaped-db-url-run": lambda n: "postgres:\\/\\/a" * n,
    "escaped-separators": lambda n: "redis:\\/\\/" * n,
    "escaped-dsn-list": lambda n: ",".join(
        ['"postgres:\\/\\/db.internal:5432\\/app"'] * n
    ),
    "escaped-long-host": lambda n: "postgres:\\/\\/u:p@" + "a" * n,
}

HOSTILE = {"1980": _H1980, "3174": _H3174, "3303": _H3303, "3291": _H3291}
