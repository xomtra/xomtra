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
        "violations do not fail",
        "        return 1\n    print(f",
        "        return 0\n    print(f",
    ),
    (SCRIPT, "the scan's violations are dropped", "    wrong += check(", "    wrong = check("),
    (SCRIPT, "the comparison is dropped", "    wrong += check(image, found, served, listed)\n", ""),
    (
        SCRIPT,
        "only the lower case is forbidden",
        '"commvault|cvpysdk", re.IGNORECASE',
        '"commvault|cvpysdk"',
    ),
    (SCRIPT, "the vendor's library is allowed", '"commvault|cvpysdk"', '"commvault"'),
    (
        SCRIPT,
        "forbidden at the start of a path only",
        "if FORBIDDEN.search(p)]",
        "if FORBIDDEN.match(p)]",
    ),
    (
        SCRIPT,
        "the content is not searched",
        'if FORBIDDEN.search(read(path).decode("utf-8", "replace")):',
        "if False:",
    ),
    (
        SCRIPT,
        "a file that is not UTF-8 is skipped",
        '.decode("utf-8", "replace")',
        '.decode("ascii", "ignore")[:0]',
    ),
    (SCRIPT, "our scripts are skipped", 'not path.startswith("usr/local/lib/xomtra/")', "True"),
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
        r'r"^(.*/(?:site|dist)-packages)/(.+)$"',
        r'r"^(app/.*/(?:site|dist)-packages)/(.+)$"',
    ),
    (
        SCRIPT,
        "a module without an owner is skipped",
        "elif match or (path.endswith(CODE)",
        "elif (path.endswith(CODE)",
    ),
    (
        SCRIPT,
        "loose code in packages only",
        "elif match or (path.endswith(CODE) and not SYSTEM.match(path)):",
        "elif match:",
    ),
    (
        SCRIPT,
        "loose Python source only",
        'CODE = (".py", ".pyc", ".pyz", ".pth", ".egg", ".whl", ".zip")',
        'CODE = (".py",)',
    ),
    (
        SCRIPT,
        "loose code is not compared",
        '    wrong += compare("loose code", found[""]["loose"], expected["loose"])\n',
        "",
    ),
    (
        SCRIPT,
        "packages are not compared",
        'list(compare("package", set(found) - {""}, expected["packages"]))',
        "[]",
    ),
    (
        SCRIPT,
        "a missing item is fine",
        "for item in sorted(set(allowed) - found):",
        "for item in ():",
    ),
    (
        SCRIPT,
        "an extra item is fine",
        "for item in sorted(found - set(allowed)):",
        "for item in ():",
    ),
    (
        SCRIPT,
        "libraries are not compared",
        'for kind in ("libraries", "clients", "tables"):',
        'for kind in ("clients", "tables"):',
    ),
    (
        SCRIPT,
        "clients are not compared",
        'for kind in ("libraries", "clients", "tables"):',
        'for kind in ("libraries", "tables"):',
    ),
    (
        SCRIPT,
        "tables are not compared",
        'for kind in ("libraries", "clients", "tables"):',
        'for kind in ("libraries", "clients"):',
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
    (SCRIPT, "sockets are no client", "    socket http.client", "    http.client"),
    (SCRIPT, "other programs are no client", "    subprocess httpx httpx2", "    httpx httpx2"),
    (SCRIPT, "tables in capitals only", '([^\\s(]+)",\n    re.IGNORECASE,', '([^\\s(]+)",\n    0,'),
    (
        SCRIPT,
        "the first table of a text only",
        "for m in CREATE_TABLE.findall(text)}",
        "for m in CREATE_TABLE.findall(text)[:1]}",
    ),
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
    (
        SCRIPT,
        "a tool registered by a call is not seen",
        'found.add(f"{called(node)}() in {module}")',
        "pass",
    ),
    (
        SCRIPT,
        "resources and prompts are not seen",
        'found.add(f"{called(decorator)} {node.name} in {module}")',
        "pass",
    ),
    (SCRIPT, "an empty image passes", 'raise UnreadableError("the image has no files")', "pass"),
    (
        SCRIPT,
        "hard links are not read",
        "if member.issym() or not (member.isfile() or member.islnk()):",
        "if not member.isreg():",
    ),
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
        '        raise UnreadableError("the MCP server did not say what it registers")',
        '        kinds = ("tools", "resources", "resource_templates", "prompts")\n'
        "        return wrong, found, dict.fromkeys(kinds, [])",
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
    (LIST, "a kind is not on the list", "resource_templates = []\n", ""),
    (
        LIST,
        "a computed import is allowed",
        '  "cryptography",\n',
        '  "<computed>",\n  "cryptography",\n',
    ),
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
    (RULES, "a longer number is a commit", r"[0-9a-f]{40}\b", "[0-9a-f]{40}"),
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
        PUBLISH_CHECK.replace("release_contents", "other"),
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
    (CI, "another image is examined", ADDON_CHECK, ADDON_CHECK.replace("addon:ci", "addon:old")),
    (
        CI,
        "the add-on job is skipped",
        "    name: upgrade (add-on)\n",
        "    name: upgrade (add-on)\n    if: github.event_name == 'push'\n",
    ),
    (
        CI,
        "one image of the build is left out",
        "for image in xomtra-mcp xomtra-ingest xomtra-caddy; do",
        "for image in xomtra-mcp xomtra-caddy; do",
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
]


def run(fault: tuple[str, str, str, str] | None) -> str:
    """'' when the tests saw the fault (or passed without one), else what went wrong."""
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder)
        for name in (SCRIPT, LIST, RULES, TEST):
            (copy / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / name, copy / name)
        shutil.copy(ROOT / "scripts/xfail_rules.py", copy / "scripts")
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
