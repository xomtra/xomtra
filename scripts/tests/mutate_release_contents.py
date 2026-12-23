"""Seeded faults for the check of the published images (ADR 144 points 3 and 8):
``test_release_contents_negative.py``.

Written by a session other than the author of PR #356. Each fault weakens one rule of
``scripts/ci/release_contents.py``, of the risk evidence in ``scripts/pr_rules.py`` or of
the steps in the workflows, in a temporary copy.

    uv run python scripts/tests/mutate_release_contents.py

Exit status 0 when the unchanged code passes and every fault is caught by a failed test.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TEST = "scripts/tests/test_release_contents_negative.py"
SCRIPT = "scripts/ci/release_contents.py"
RULES = "scripts/pr_rules.py"
CI = ".github/workflows/ci.yml"
RELEASE = ".github/workflows/release.yml"
LIST = "scripts/ci/release_contents.toml"

PUBLISH_CHECK = (
    "        env:\n          DIGEST: ${{ steps.push.outputs.digest }}\n"
    "        run: python3 scripts/ci/release_contents.py"
)
ADDON_CHECK = "run: python3 scripts/ci/release_contents.py xomtra-addon xomtra-addon:ci"
VERIFY = 'scripts/ci/verify-signature.sh "$GH_REPO" "$REGISTRY/$image@$digest" "$GITHUB_SHA"'

# (file, name, original text, faulty text); the original must occur exactly once.
FAULTS = [
    (
        SCRIPT,
        "every module name of Python's directory",
        "return not name or name in sys.stdlib_module_names or bool(more.fullmatch(name))",
        "return True",
    ),
    (
        SCRIPT,
        "the start of a module name is enough",
        "bool(more.fullmatch(name))",
        'name.startswith("json")',
    ),
    (
        SCRIPT,
        "the names of Python count for its libraries",
        "more = DYNLOAD_MORE if module[1] else STDLIB_MORE",
        "more = STDLIB_MORE",
    ),
    (
        SCRIPT,
        "code of the system by its place only",
        "return bool(SYSTEM.match(path)) and not (CODE.match(content) or CODE_NAME.search(path))",
        "return bool(SYSTEM.match(path))",
    ),
    (
        SCRIPT,
        "code by its name only",
        "not (CODE.match(content) or CODE_NAME.search(path))",
        "not CODE_NAME.search(path)",
    ),
    (
        SCRIPT,
        "code by its content only",
        "not (CODE.match(content) or CODE_NAME.search(path))",
        "not CODE.match(content)",
    ),
    (SCRIPT, "scripts are no code", 'rb"#!|\\x7fELF|\\x00asm"', 'rb"\\x7fELF|\\x00asm"'),
    (SCRIPT, "programs are no code", 'rb"#!|\\x7fELF|\\x00asm"', 'rb"#!|\\x00asm"'),
    (SCRIPT, "wasm is no code", 'rb"#!|\\x7fELF|\\x00asm"', 'rb"#!|\\x7fELF"'),
    (SCRIPT, "every script of dpkg's directory", 'r"var/lib/dpkg/info/|', 'r"var/lib/dpkg/|'),
    (
        SCRIPT,
        "any program that starts like Python",
        'pydoc)3?(?:\\.\\d+)?(?:-config)?$)"',
        'pydoc))"',
    ),
    (SCRIPT, "attach in capitals only", "|(?i:\\b(attach)\\s+['\"])", ""),
    (SCRIPT, "other clouds are not seen", "s3|gcs|gs|", "s3|gs|"),
    (SCRIPT, "exec in place is not seen", "execve execvp execvpe", "execve execvpe"),
    (SCRIPT, "spawn is not seen", "    posix_spawn posix_spawnp", "    posix_spawnp"),
    (SCRIPT, "the scan's violations are dropped", "    wrong += check(", "    wrong = check("),
    (
        SCRIPT,
        "every package of the lock is third party",
        'if p["source"].get("registry") == PYPI}',
        "}",
    ),
    (SCRIPT, "every index counts as PyPI", '.get("registry") == PYPI', '.get("registry")'),
    (
        SCRIPT,
        "names are not normalised",
        'return re.sub(r"[-_.]+", "-", name).lower()',
        "return name",
    ),
    (
        SCRIPT,
        "a package without RECORD is skipped",
        'raise UnreadableError(f"/{path}: no name or no RECORD")',
        "continue",
    ),
    (
        SCRIPT,
        "packages of the environment only",
        'r"^(.*/(?:site|dist)-packages)/(.+)$"',
        'r"^(app/.*/(?:site|dist)-packages)/(.+)$"',
    ),
    (
        SCRIPT,
        "packages are not compared",
        'list(compare("package", set(found) - {""}, expected["packages"]))',
        "[]",
    ),
    (
        SCRIPT,
        "tools in the code are not compared",
        '        wrong += compare(f"{name}, MCP tool in the code", found[name]["tools"], tools)\n',
        "",
    ),
    (
        SCRIPT,
        "tools are free in every package",
        'if name == "xomtra-mcp" else []',
        "if name else []",
    ),
    (
        SCRIPT,
        "an unknown image passes",
        'return [f"image {image} is not on the list"]',
        "return []",
    ),
    (SCRIPT, "any suffix of the add-on is known", "-(?:amd64|aarch64)$", "-.*$"),
    (
        SCRIPT,
        "imports at the top of the module only",
        "    for node in ast.walk(tree):\n        if isinstance(node, ast.Import):",
        "    for node in tree.body:\n        if isinstance(node, ast.Import):",
    ),
    (
        SCRIPT,
        "from imports are not seen",
        'found |= {f"{node.module}.{alias.name}" for alias in node.names}',
        "pass",
    ),
    (
        SCRIPT,
        "a computed import is ignored",
        'first.value if plain else "<computed>"',
        'first.value if plain else "os"',
    ),
    (
        SCRIPT,
        "__import__ is ignored",
        'if function in ("import_module", "__import__"):',
        'if function in ("import_module",):',
    ),
    (SCRIPT, "sockets are no client", "    socket _socket", "    _socket"),
    (SCRIPT, "other programs are no client", "connection subprocess httpx", "connection httpx"),
    (
        SCRIPT,
        "tables in f-strings are not seen",
        '        if isinstance(node, ast.JoinedStr):\n            text = ""',
        '        if False:\n            text = ""',
    ),
    (
        SCRIPT,
        "async tools are not seen",
        "ast.FunctionDef | ast.AsyncFunctionDef",
        "ast.FunctionDef",
    ),
    (
        SCRIPT,
        "the name given to a tool is not used",
        "if given else node.name)",
        "if False else node.name)",
    ),
    (SCRIPT, "an empty image passes", 'raise UnreadableError("the image has no files")', "pass"),
    (SCRIPT, "the container stays", '        docker("rm", "--force", container)', "        pass"),
    (SCRIPT, "the server has a network", '"--network", "none", ', ""),
    (
        SCRIPT,
        "a failed command is ignored",
        "        check=True,\n        text=True,",
        "        check=False,\n        text=True,",
    ),
    (
        SCRIPT,
        "the server is not asked",
        '    if "xomtra-mcp" not in found:\n        return wrong, found, None',
        "    if True:\n        return wrong, found, None",
    ),
    (
        SCRIPT,
        "a server that was not asked is fine",
        'if ("xomtra-mcp" in expected["packages"]) != (served is not None):',
        "if False:",
    ),
    (SCRIPT, "the last answer counts", "if len(lines) != 1:", "if not lines:"),
    (
        SCRIPT,
        "a missing answer is empty",
        '        raise UnreadableError(f"no answer of the image ({word.strip()})")',
        (
            '        kinds = ("tools", "resources", "resource_templates", "prompts")\n'
            "        return dict.fromkeys(kinds, [])"
        ),
    ),
    (
        SCRIPT,
        "a kind the server leaves out is empty",
        "set((served or {})[kind])",
        "set((served or {}).get(kind, []))",
    ),
    (
        SCRIPT,
        "the server's answer is not compared",
        'for kind in listed["mcp"] if served is not None else ():',
        "for kind in ():",
    ),
    (SCRIPT, "violations do not fail", "    return int(failed)", "    return 0"),
    (
        SCRIPT,
        "only the last image counts",
        "failed = failed or bool(wrong)",
        "failed = bool(wrong)",
    ),
    (
        SCRIPT,
        "the first image only",
        "zip(names, references, strict=True):\n        # One",
        "list(zip(names, references, strict=True))[:1]:\n        # One",
    ),
    (
        SCRIPT,
        "a missing reference is ignored",
        "if not names or len(names) != len(references):",
        "if not names:",
    ),
    (
        SCRIPT,
        "the comparison is dropped",
        "        wrong += check(image, found, served, listed)\n",
        "",
    ),
    (SCRIPT, "only the lower case is forbidden", 'cvpysdk", re.IGNORECASE)', 'cvpysdk")'),
    (SCRIPT, "the vendor's library is allowed", 'comm[\\W_]*vault|cvpysdk"', 'comm[\\W_]*vault"'),
    (SCRIPT, "one spelling is forbidden", 'rb"comm[\\W_]*vault', 'rb"commvault'),
    (
        SCRIPT,
        "forbidden at the start of a path only",
        "any(n.search(p.encode()) for n in names)",
        "any(n.match(p.encode()) for n in names)",
    ),
    (SCRIPT, "the content is not searched", "if forbidden(read(p))]", "if False]"),
    (
        SCRIPT,
        "the content of packages only",
        "if forbidden(read(p))]",
        "if PACKAGES_DIR.match(p) and forbidden(read(p))]",
    ),
    (
        SCRIPT,
        "the settings are not searched",
        "if FORBIDDEN.search(settings) or CONNECTOR.search(settings):",
        "if False:",
    ),
    (
        SCRIPT,
        "the system is not left to its own files",
        "and (match or not (merged(path) in system or brought(source, read(path))))",
        'and (match or not (path.startswith("usr/") or brought(source, read(path))))',
    ),
    (
        SCRIPT,
        "the state of the system is free",
        "|var/(?:lib/(?:dpkg|apt|pam|systemd)/",
        "|var/(?:lib/",
    ),
    (
        SCRIPT,
        "every setting is free",
        "|etc/(?:alternatives|apk|apt|",
        "|etc/(?:s6-overlay|cron.d|",
    ),
    (
        SCRIPT,
        "a file next to the packages is free",
        "and (match or not (merged",
        "and not (match or (merged",
    ),
    (
        SCRIPT,
        "every name of a distribution anywhere",
        'known.add(merged(f"{folder}/{line[2:]}".lstrip("/")))',
        'known |= {f"{d}/{line[2:]}" for d in (folder, "bin", "usr/bin")}',
    ),
    (
        SCRIPT,
        "/bin and /usr/bin are two",
        'return re.sub(r"^usr/(?=s?bin/|lib(?:64)?/)", "", path)',
        "return path",
    ),
    (
        SCRIPT,
        "loose files are not compared",
        '    wrong += compare("loose file", found[""]["loose"], expected["loose"])\n',
        "",
    ),
    (
        SCRIPT,
        "a missing item is fine",
        "for item in sorted(set(allowed) - found - used):",
        "for item in ():",
    ),
    (
        SCRIPT,
        "an extra item is fine",
        "for item in sorted(found - covered - set(allowed)):",
        "for item in ():",
    ),
    (
        SCRIPT,
        "one pattern covers everything",
        "covered = {f for f in found if any(matches(f, a) for a in patterns)}",
        "covered = found if patterns else set()",
    ),
    (
        SCRIPT,
        "a pattern anywhere in the path",
        "covered = {f for f in found if any(matches(f, a) for a in patterns)}",
        'covered = {f for f in found if any(matches(f, "**" + a) for a in patterns)}',
    ),
    (
        SCRIPT,
        "a pattern without a file is fine",
        "used = {a for a in patterns if any(matches(f, a) for f in found)}",
        "used = set(patterns)",
    ),
    (
        SCRIPT,
        "files are not compared",
        'KINDS = ("files", "requires", "libraries", "clients", "tables", "registrations")',
        'KINDS = ("requires", "libraries", "clients", "tables", "registrations")',
    ),
    (
        SCRIPT,
        "requires are not compared",
        'KINDS = ("files", "requires", "libraries", "clients", "tables", "registrations")',
        'KINDS = ("files", "libraries", "clients", "tables", "registrations")',
    ),
    (
        SCRIPT,
        "libraries are not compared",
        'KINDS = ("files", "requires", "libraries", "clients", "tables", "registrations")',
        'KINDS = ("files", "requires", "clients", "tables", "registrations")',
    ),
    (
        SCRIPT,
        "clients are not compared",
        'KINDS = ("files", "requires", "libraries", "clients", "tables", "registrations")',
        'KINDS = ("files", "requires", "libraries", "tables", "registrations")',
    ),
    (
        SCRIPT,
        "tables are not compared",
        'KINDS = ("files", "requires", "libraries", "clients", "tables", "registrations")',
        'KINDS = ("files", "requires", "libraries", "clients", "registrations")',
    ),
    (
        SCRIPT,
        "registrations are not compared",
        'KINDS = ("files", "requires", "libraries", "clients", "tables", "registrations")',
        'KINDS = ("files", "requires", "libraries", "clients", "tables")',
    ),
    (
        SCRIPT,
        "tables in capitals only",
        'name\\s+([^\\s,)]+)",\n    re.IGNORECASE,',
        'name\\s+([^\\s,)]+)",\n    0,',
    ),
    (SCRIPT, "models are not seen", "|\\bMODEL\\s*\\(", "|\\bMODELS\\s*\\("),
    (
        SCRIPT,
        "the first table of a text only",
        "in CREATE_TABLE.findall(text):",
        "in CREATE_TABLE.findall(text)[:1]:",
    ),
    (
        SCRIPT,
        "a table without a name is ignored",
        '(table or model or "{}")',
        '(table or model or "states")',
    ),
    (
        SCRIPT,
        "a computed table belongs to no module",
        'f"{name}: {item}" if "{" in item else item',
        "item",
    ),
    (SCRIPT, "SQL files are not read", 'elif name.endswith(".sql"):', "elif False:"),
    (
        SCRIPT,
        "SQL clients are not seen",
        "for match in SQL_CLIENT.finditer(text):",
        "for match in ():",
    ),
    (
        SCRIPT,
        "other databases are not seen",
        "\\b(ATTACH|INSTALL|LOAD)\\s+['\"{\\w]|(?i:\\b(attach)\\s+['\"])",
        "\\b(INSTALL|LOAD)\\s+['\"{\\w]",
    ),
    (SCRIPT, "http without TLS is not seen", "(https?|s3|", "(https|s3|"),
    (
        SCRIPT,
        "calls that reach out are not seen",
        'if word in CALLS or word == "system":',
        "if False:",
    ),
    (SCRIPT, "os.system is not seen", ' or word == "system":', ":"),
    (SCRIPT, "the package of a client is not seen", ' or imported == client.split(".")[0]:', ":"),
    (SCRIPT, "exec is not seen", 'in ("exec", "eval") or', 'in ("eval",) or'),
    (SCRIPT, "runpy is not seen", ' or "runpy." in ast.unparse(node.func):', ":"),
    (
        SCRIPT,
        "import_module under another name",
        '{"import_module", "run_path", "run_module"} & {a.name for a in node.names}',
        "False",
    ),
    (
        SCRIPT,
        "registrations by a bare name of the server",
        "if isinstance(node, ast.Attribute) and id(node) not in seen:",
        "if False:",
    ),
    (SCRIPT, "getattr is not seen", 'in ("getattr", "attrgetter"):', "in ():"),
    (
        SCRIPT,
        "imports of fastmcp are not seen",
        '(node.module or "").startswith("fastmcp")',
        "False",
    ),
    (SCRIPT, "options of the server are not seen", 'last(node.func) == "FastMCP":', "False:"),
    (
        SCRIPT,
        "middleware is not seen",
        "create_proxy add_middleware add_transform",
        "create_proxy add_transform",
    ),
    (
        SCRIPT,
        "transforms are not seen",
        "create_proxy add_middleware add_transform",
        "create_proxy add_middleware",
    ),
    (
        SCRIPT,
        "hard links are not read",
        "if not (member.isfile() or member.islnk()):",
        "if not member.isreg():",
    ),
    (
        SCRIPT,
        "a link in a package is read as text",
        "if PACKAGES_DIR.match(path):\n                            raise",
        "if False:\n                            raise",
    ),
    (
        SCRIPT,
        "the target of a link is not searched",
        "return member.linkname.encode()",
        'return b""',
    ),
    (
        SCRIPT,
        "the dependencies keep their spelling",
        'items["requires"] |= {normal(w.decode()) for w in wanted}',
        'items["requires"] |= {w.decode() for w in wanted}',
    ),
    (LIST, "a kind is not on the list", "resource_templates = []\n", ""),
    (
        RULES,
        "a release branch is not known",
        "        return []\n    found = RISK",
        "        return []\n    return []\n    found = RISK",
    ),
    (RULES, "comments count", 'RISK.findall(COMMENT.sub("", body))', "RISK.findall(body)"),
    (RULES, "the first line counts", "if len(found) != 1:", "if not found:"),
    (
        RULES,
        "the statement anywhere in the line",
        'r"^no code of phases M3, M4, M5 or M7 since',
        'r"^.*no code of phases M3, M4, M5 or M7 since',
    ),
    (RULES, "a link to the commit is enough", "(?<![0-9a-f/])[0-9a-f]{40}", "[0-9a-f]{40}"),
    (RULES, "a longer number is a commit", "[0-9a-f]{40}\\b", "[0-9a-f]{40}"),
    (
        RULES,
        "the CI run is not asked for",
        're.compile(_REPO + r"actions/runs/\\d+")',
        're.compile("")',
    ),
    (
        RULES,
        "the negative tests are not asked for",
        're.compile(_REPO + r"pull/\\d+")',
        're.compile("")',
    ),
    (
        RULES,
        "a link to any site",
        'negative tests": re.compile(_REPO + r"pull',
        'negative tests": re.compile(r"/pull',
    ),
    (
        CI,
        "the check in publish is removed",
        PUBLISH_CHECK,
        (
            "        env:\n"
            "          DIGEST: ${{ steps.push.outputs.digest }}\n"
            "        run: python3 scripts/ci/other.py"
        ),
    ),
    (
        CI,
        "publish goes on after a failed check",
        PUBLISH_CHECK,
        "        continue-on-error: true\n" + PUBLISH_CHECK,
    ),
    (
        CI,
        "the check in publish by condition",
        PUBLISH_CHECK,
        "        if: matrix.platform == 'linux/amd64'\n" + PUBLISH_CHECK,
    ),
    (
        CI,
        "the tag instead of the digest",
        '"${{ matrix.image }}" "${IMAGE}@${DIGEST}"',
        '"${{ matrix.image }}" "${IMAGE}:main"',
    ),
    (
        CI,
        "publish does not wait for the add-on",
        "trivy, contract, addon, upgrade-compose, upgrade-addon]",
        "trivy, contract, addon, upgrade-compose]",
    ),
    (
        CI,
        "publish after failed jobs",
        "    if: github.event_name == 'push'\n    runs-on: ${{ matrix.runner }}",
        "    if: always() && github.event_name == 'push'\n    runs-on: ${{ matrix.runner }}",
    ),
    (CI, "both architectures on one runner", "runner: ubuntu-26.04-arm", "runner: ubuntu-26.04"),
    (CI, "a failure of the add-on is hidden", ADDON_CHECK, ADDON_CHECK + " || true"),
    (
        CI,
        "another image is examined",
        ADDON_CHECK,
        "run: python3 scripts/ci/release_contents.py xomtra-addon xomtra-addon:old",
    ),
    (
        CI,
        "the add-on job is skipped",
        "    name: upgrade (add-on)\n",
        "    name: upgrade (add-on)\n    if: github.event_name == 'push'\n",
    ),
    (
        CI,
        "the add-on job publishes",
        "scope=xomtra-addon-amd64\n      # Here and not",
        "scope=xomtra-addon-amd64\n          outputs: type=registry\n      # Here and not",
    ),
    (
        CI,
        "pull requests by path",
        "on:\n  pull_request:\n",
        "on:\n  pull_request:\n    paths: [services/**]\n",
    ),
    (RELEASE, "the signature is not needed", VERIFY, VERIFY + " || true"),
    (RELEASE, "the signature is not verified", VERIFY, "true"),
    (
        CI,
        "one image of the build is left out",
        "            xomtra-ingest xomtra-ingest:ci xomtra-caddy",
        "            xomtra-caddy",
    ),
    (
        CI,
        "an image under the name of another",
        "xomtra-ingest xomtra-ingest:ci xomtra-caddy",
        "xomtra-ingest xomtra-mcp:ci xomtra-caddy",
    ),
    (
        CI,
        "publish pushes the tags",
        "          tags: ${{ env.IMAGE }}\n",
        "          tags: ${{ steps.meta.outputs.tags }}\n",
    ),
    (
        CI,
        "publish does not push by digest",
        "push=true,push-by-digest=true,name-canonical=true",
        "push=true",
    ),
    (
        CI,
        "another digest is tagged",
        '--tag "$tag" "${IMAGE}@${DIGEST}"',
        '--tag "$tag" "${IMAGE}:main"',
    ),
    (
        CI,
        "the tags follow after a failure",
        "      - name: Tag the examined digest\n",
        "      - name: Tag the examined digest\n        if: always()\n",
    ),
    (
        SCRIPT,
        "compiled files are not compared",
        "if pairs := compiled(files, found):",
        "if pairs := []:",
    ),
    (
        SCRIPT,
        "the difference of compiled files is dropped",
        'wrong += [f"{path}: compiled from another source" for path in different]',
        "different.clear()",
    ),
    (
        SCRIPT,
        "compiled files of loose sources are free",
        'listed = "/" + source in found[""]["loose"] or bool(match and match[2] in modules)',
        "listed = bool(match and match[2] in modules)",
    ),
    (
        SCRIPT,
        "compiled files of modules are free",
        'listed = "/" + source in found[""]["loose"] or bool(match and match[2] in modules)',
        'listed = "/" + source in found[""]["loose"]',
    ),
    (
        SCRIPT,
        "only the first compiled file is compared",
        "        if source != path and source in files and listed:",
        "        if source != path and source in files and listed and not pairs:",
    ),
    (
        SCRIPT,
        "the level of a compiled file is ignored",
        "optimize=int(level[1]) if level else 0",
        "optimize=0",
    ),
    (
        SCRIPT,
        "the marker of Python in a compiled file is ignored",
        "if data[:4] != importlib.util.MAGIC_NUMBER or marshal",
        "if marshal",
    ),
    (
        SCRIPT,
        "only the marker of Python is compared",
        " or marshal.loads(data[16:]) != code:",
        ":",
    ),
    (
        SCRIPT,
        "only the instructions are compared",
        "marshal.loads(data[16:]) != code:",
        "marshal.loads(data[16:]).co_code != code.co_code:",
    ),
    (
        SCRIPT,
        "the program loads what the image starts Python with",
        'python = ("-I", "-S", "-c", BYTECODE)',
        'python = ("-c", BYTECODE)',
    ),
    (
        SCRIPT,
        "the program gets no list",
        '*(["--interactive"] if kwargs else [])',
        "*[]",
    ),
    (
        SCRIPT,
        "any end of a compiled name",
        '\\.cpython-\\d+(\\.opt-\\d)?\\.pyc$", r"\\1.py", path)',
        '\\.cpython-\\d+(\\.opt-\\d+)?\\.pyc$", r"\\1.py", path)',
    ),
    (
        SCRIPT,
        "two answers count as one",
        "if len(lines) != 1:",
        "if not lines:",
    ),
    (
        SCRIPT,
        "the connector is allowed in a path",
        "names = (FORBIDDEN, CONNECTOR)",
        "names = (FORBIDDEN,)",
    ),
    (
        SCRIPT,
        "an empty folder has any name",
        "                wrong += banned(p for p, m in members.items() if m.isdir())\n",
        "",
    ),
    (SCRIPT, "the connector in one case only", 'rb"rdbms", re.IGNORECASE)', 'rb"rdbms")'),
    (
        SCRIPT,
        "compiled libraries may not use the word",
        "(owner.get(source) if source in files else None)\n    return",
        "None\n    return",
    ),
    (
        SCRIPT,
        "a library speaks for every path",
        "return package in known and bool(PACKAGES_DIR.match(path))",
        "return package in known",
    ),
    (
        SCRIPT,
        "our packages may use the word",
        "return package in known and bool(",
        "return bool(package) and bool(",
    ),
    (SCRIPT, "the settings may name the connector", " or CONNECTOR.search(settings)", ""),
    (
        SCRIPT,
        "the connector is allowed in a file",
        "for path in files if forbidden(read(path), CONNECTOR)]",
        "for path in ()]",
    ),
    (
        SCRIPT,
        "libraries may not use the word",
        "            library(path, files, owner, known)\n            or path in debian",
        "            path in debian",
    ),
    (
        SCRIPT,
        "the distribution may not use the word",
        "            or path in debian\n",
        "",
    ),
    (
        SCRIPT,
        "every file of the distribution may use the word",
        "            or path in debian\n",
        "            or merged(path) in system\n",
    ),
    (
        SCRIPT,
        "the list of the distribution may not use the word",
        '            or re.fullmatch(r"var/lib/dpkg/(?:status|available)(?:-old)?", path)\n',
        "",
    ),
    (
        SCRIPT,
        "every file beside the list may use the word",
        're.fullmatch(r"var/lib/dpkg/(?:status|available)(?:-old)?", path)',
        'path.startswith("var/lib/dpkg/")',
    ),
    (
        SCRIPT,
        "a checksum counts for every file",
        "    known = {(checksum, merged(name)) for checksum, name in sums}",
        "    known = {(checksum, merged(name)) for checksum, _ in sums for name in files}",
    ),
    (
        SCRIPT,
        "settings of the distribution have no checksum",
        '        elif path == "var/lib/dpkg/status":',
        '        elif path == "":',
    ),
    (
        SCRIPT,
        "/bin and /usr/bin are two in the checksums",
        "(checksum, merged(name)) for checksum, name in sums",
        "(checksum, name) for checksum, name in sums",
    ),
]


def run(fault: tuple[str, str, str, str] | None) -> str:
    """'' when the tests saw the fault (or passed without one), else what went wrong."""
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder)
        for name in (SCRIPT, LIST, RULES, TEST):
            (copy / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / name, copy / name)
        for name in ("xfail_rules.py", "evaluation_criteria.toml"):  # pr_rules.py reads them
            shutil.copy(ROOT / "scripts" / name, copy / "scripts")
        shutil.copytree(ROOT / ".github/workflows", copy / ".github/workflows")
        if fault:
            name, _, old, new = fault
            text = (copy / name).read_text(encoding="utf-8")
            if text.count(old) != 1:
                return "does not apply"
            (copy / name).write_text(text.replace(old, new), encoding="utf-8")
        command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", TEST]
        result = subprocess.run(command, cwd=copy, capture_output=True, text=True, check=False)  # noqa: S603
        if fault is None:
            return "" if result.returncode == 0 else result.stdout
        # 1: a test failed; a file that no longer loads (2) is no caught fault.
        return {0: "survives", 1: ""}.get(result.returncode, "breaks the tests")


def main() -> int:
    if broken := run(None):
        print(broken)
        return 1
    with ThreadPoolExecutor(os.cpu_count() or 1) as pool:
        results = list(pool.map(run, FAULTS))
    for (name, title, _, _), result in zip(FAULTS, results, strict=True):
        if result:
            print(f"{result}: {name}: {title}")
    print(f"{results.count('')} of {len(FAULTS)} faults caught")
    return 1 if any(results) else 0


if __name__ == "__main__":
    sys.exit(main())
