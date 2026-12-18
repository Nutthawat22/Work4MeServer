"""Check the final Git candidate against the submitted project's test contract."""

import json
import re

from .catalog import unique_fields
from .errors import ConfigError
from .git_delivery import delivery_git
from .runner import AttemptFailure


def script_names(command):
    if len(command) < 2 or command[0] != "npm":
        return ()
    if command[1] in ("run", "run-script") and len(command) >= 3:
        name = command[2]
    elif command[1] in ("test", "t", "tst"):
        name = "test"
    else:
        return ()
    return name, "pre" + name, "post" + name


async def require_preserved_checks(location: str, base: str, candidate: str, inputs: dict) -> None:
    invalid = AttemptFailure("verification", "Candidate changed or removed required project checks",
                             retryable=False, stage="test")
    names = {name for suite in ("unit", "integration") for name in script_names(inputs[suite])}
    if names:
        async def scripts(revision):
            raw = await delivery_git(location, "show", f"{revision}:package.json")
            try:
                package = json.loads(raw, object_pairs_hook=unique_fields)
            except (ValueError, ConfigError, RecursionError):
                raise invalid from None
            if not isinstance(package, dict) or not isinstance(package.get("scripts"), dict):
                raise invalid
            return package["scripts"]

        original = await scripts(base)
        current = await scripts(candidate)
        if any(original.get(name) != current.get(name) for name in names):
            raise invalid

    # Catch removed test files, assertions and newly disabled cases. Review handles semantic changes.
    diff = await delivery_git(location, "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                              "--unified=0", base, candidate, "--", "*.test.*", "*.spec.*",
                              "test/*", "tests/*", "*/__tests__/*", "__tests__/*")
    if re.search(r"(?m)^deleted file mode |^\+.*\b(?:test|it|describe)\.(?:skip|only|todo)\b", diff):
        raise invalid
    for patch in re.split(r"(?m)^diff --git ", diff):
        for pattern in (r"\b(?:test|it|describe)\s*\(", r"\b(?:assert|expect)\b"):
            removed = sum(len(re.findall(pattern, line)) for line in patch.splitlines() if line.startswith("-"))
            added = sum(len(re.findall(pattern, line)) for line in patch.splitlines() if line.startswith("+"))
            if removed > added:
                raise invalid
