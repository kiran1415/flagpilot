import asyncio
import json
from unittest.mock import Mock

from test_workflows import CONFIG, INTENT, OBJECTIVE

from flagpilot.auth import Redactor
from flagpilot.tools.cli_tools import CLIProvider
from flagpilot.tools.registry import Registry
from flagpilot.workflows.engine import Workflows
from flagpilot.workflows.models import Request


class InstalledCLI(CLIProvider):
    """Replay v2 help and curated JSON at the subprocess boundary."""

    def __init__(self):
        self.cache = {}
        self._benchmark_key = None
        self.feature = None
        self.state = None
        self.writes = []

    async def _run(self, argv):
        paths = {
            "organisation list": "",
            "project list": "",
            "environment list": "",
            "feature list": "",
            "feature create": "<name>",
            "segment list": "",
            "flag get": "<feature>",
            "flag update": "<feature>",
        }
        if argv[-1] == "--help":
            path = argv[:-1]
            children = sorted(
                {
                    p.split()[len(path)]
                    for p in paths
                    if p.split()[: len(path)] == path and len(p.split()) > len(path)
                }
            )
            label = " ".join(path)
            tail = "[command]" if children else paths[label]
            usage = " ".join(["flagsmith", *path, tail, "[flags]"])
            return (
                "Usage:\n  "
                + usage
                + "\nAvailable Commands:\n"
                + "\n".join(f"  {name} command" for name in children)
                + "\nGlobal Flags:\n"
                + "\n".join(
                    f"  --{flag}   option"
                    for flag in [
                        "organisation string",
                        "project string",
                        "environment string",
                        "type string",
                        "value string",
                        "variants string",
                        "weight strings",
                        "include-archived",
                        "enable",
                        "json",
                        "yes",
                    ]
                )
            )
        path = " ".join(argv[:2])
        if path == "organisation list":
            result = [{"id": 1, "name": "Shop"}]
        elif path == "project list":
            result = [{"id": 2, "name": "Store", "organisation": 1}]
        elif path == "environment list":
            result = [
                {"id": 3, "name": "Staging", "api_key": "private-env-ref", "project": 2}
            ]
        elif path == "segment list":
            result = []
        elif path == "feature list":
            result = [self.feature] if self.feature else []
        elif path == "feature create":
            self.writes.append(argv)
            options = json.loads(argv[argv.index("--variants") + 1])
            self.feature = {
                "id": 6,
                "name": argv[2],
                "enabled": False,
                "default_value": "control",
                "variants": [{**options[0], "id": 9}],
            }
            self.state = {
                "feature": argv[2],
                "enabled": False,
                "value": "control",
                "variants": self.feature["variants"],
            }
            result = self.feature
        elif path == "flag update":
            assert (
                argv[argv.index("--environment") + 1] == "private-env-ref"
                and "--enable" in argv
            )
            assert argv[argv.index("--weight") + 1] == "9=20.0"
            self.writes.append(argv)
            self.state = {
                **self.state,
                "enabled": True,
                "variants": [{"id": 9, "value": "treatment", "weight": 20}],
            }
            result = {"accepted": True}
        elif path == "flag get":
            result = self.state
        else:
            raise AssertionError(path)
        return json.dumps(result)


def test_cli_plans_and_verifies_without_applying_project_wide_traffic():
    async def run():
        cli = InstalledCLI()
        registry = Registry(Mock(return_value=True), Mock(), Redactor(), 3)
        await registry.register("cli", cli)
        report = await Workflows(registry, CONFIG).run(Request(**INTENT), OBJECTIVE)
        assert "COMPLETED" in report and "private-env-ref" not in report
        assert (
            cli.feature["enabled"] is False
            and cli.feature["variants"][0]["weight"] == 0
        )
        assert (
            cli.state["enabled"] and len(cli.writes) == registry.approve.call_count == 2
        )

    asyncio.run(run())
