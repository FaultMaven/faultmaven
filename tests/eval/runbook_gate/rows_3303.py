"""#3303's URL rows, kept as data for the direction fuzz before #3303's build
(Fable's ruling on #3303, change 7): ``direction_fuzz`` records the verdict
``main``'s gate gives each one, so the build names every move among them.
The list names state what each row is under #3303's plan, not what the gate
does now. Real-shaped literals are written in pieces."""

# fmt: off
_PASS = "Pr0d" + "Passw0rd"
_PW = "p" + "w"
_AB = "a" + "b"
_OTHER = "Zx9q" + "Wv7"
_AWS_ID = "AKIA" + "IOSFODNN7EXAMPLE"
_AWS_VALUE = "wJalrXUtnFEMI/" + "K7MDENG/" + _PASS
_SED = "sed -E 's|https://[^:]+:[^@]+@|https://***@|' f\n"


#: No credential: no URL finding on main, and none after #3303's build. A port
#: is digits, which may be none (RFC 3986: ``file://C:/``), or a reference
#: (change 3); an '@' after the host is a path's.
URL_MUST_NOT_MATCH = [
    "https://registry.npmjs.org:443/@babel/core",
    "http://localhost:3000/@vite/client",
    "git+https://github.com:443/org/repo@v1.2.3",
    "http://[::1]:3000/@vite/client",
    '{"u": "https:\\/\\/registry.npmjs.org:443\\/@babel\\/core"}',
    "ssh://git@github.com:org/repo.git@v1",
    "https://www.google.com/maps/@37.7,-122.4,15z",
    "file://C:/Users/x@y",
    "curl http://localhost:${PORT}/@vite/client",
    "http://${HOST}:${PORT}/users/@me",
    "http://localhost:{port}/@vite/client",
    "http://localhost:<port>/@scope/pkg",
    "https://api.example.com:$PORT/v1/users/@me",
    "API=http://api:${API_PORT}/v1,OWNER=ops@example.com",
    '{"url":"http://localhost:{port}/","email":"me@example.com"}',
    # a user opening a bracket starts no slash password (an IPv6 literal, or a
    # mark a pass writes, whose ':' is no password's)
    "https://[v1.fe80::a+en1]:443/@x",
]

#: No credential, read by #3303's build as a blocking error: a port that is
#: neither digits nor a reference, whose blank-free run later holds '@' (the
#: residual over-read, named by property: change 3).
URL_NAMED_OVER_READ = [
    "git clone ssh://github.com:org/repo.git@v1",
    "s3://bucket:name/key@v",
    "http://localhost:3000:3001/@x",
    "smb://server:share/dir/file@2x.png",
]

#: A real credential the build reads: an empty user, a password holding '/'
#: (#3297), an empty host (#3301), a URL second in a list (#3303), a user
#: starting '[' (L3), a quoted escaped host, and a mixed separator spelling
#: the triggers read (Q1: ``://`` and ``:\/``).
URL_READ_BY_THE_BUILD = [
    f"https://:{_PASS}@h",
    f'{{"u": "https:\\/\\/:{_PASS}@h"}}',
    f"https://u:{_AB}/{_PASS}@h",
    f"https://{_AWS_ID}:{_AWS_VALUE}@h.example.com",
    f"postgresql://u:{_PASS}@/db?host=/run/pg",
    f"postgres://u:{_PASS}@?host=/run",
    f"postgres://u:{_PASS}@#f",
    f"postgres://u:{_PASS}@",
    f'X="https://v:{_OTHER}@h2,https://u:{_PASS}@h"',
    f'X="postgres://v:{_OTHER}@h2,postgres://u:{_PASS}@h"',
    f'X="redis://:${{P}}@cache,https://u:{_PASS}@h"',
    f"https://[abc:{_PASS}@h",
    f'{{"u": "postgres:\\/\\/u:{_PASS}@\'db\'"}}',
    f"https:\\//u:{_PASS}@h",
]

#: A real credential the build leaves unread: #3303's named limits (L1, L4, a
#: slash password whose first segment is digits or empty, key-only userinfo, '?' or
#: '#' in a non-database password, '@' in a non-database user, '\x3a'/'\x40'
#: beside a masking sed, a separator spelling the triggers do not read, alone
#: and beside a URL they do read: no reading depends on it, change 6), and a
#: query parameter's secret after a slashless host (L2, the keyed readers'
#: root: #3268).
URL_NAMED_LIMIT = [
    f"https://u:{_AB}@{_PASS}/x9@h.example.com",
    f"https://u:{_PW[0]}@ss/{_PASS}@h",
    f"postgres://u:Pr0d:\\/\\/{_PASS}@db",
    f"https://u:123/{_PASS}@h",
    f"https://u:/{_PASS}@h",
    f"https://{_PASS}@o0.ingest.example.io/1",
    f"https://u:{_AB}?{_PASS}@h",
    f"https://u:{_AB}#{_PASS}@h",
    f"https://me@x.io:{_PASS}@h",
    _SED + f"curl https://u\\x3a{_PASS}\\x40h",
    f"https:/\\/u:{_PASS}@h",
    f'{{"u":"https\\u003a\\/\\/u:{_PASS}@h"}}',
    f'{{"u":"https\\u003a\\/\\/u:{_PASS}@h","a":"https:\\/\\/x"}}',
    f"postgresql://u@db?pass={_PASS}",
    f"postgres://u:{_PW}@db?pw={_PASS}",
    f"redis://:{_PW}@cache?auth={_PASS}",
    f"postgres://u:{_PW}@db#{_PASS}",
]
# fmt: on

ROWS = {
    "URL_MUST_NOT_MATCH": URL_MUST_NOT_MATCH,
    "URL_NAMED_OVER_READ": URL_NAMED_OVER_READ,
    "URL_READ_BY_THE_BUILD": URL_READ_BY_THE_BUILD,
    "URL_NAMED_LIMIT": URL_NAMED_LIMIT,
}
