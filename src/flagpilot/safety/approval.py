import json

from rich.prompt import Confirm
from rich.table import Table
from rich.text import Text


def confirm(console, redactor, operation):
    table = Table(title="Approve a Flagsmith change", show_header=False)
    table.add_column("Field")
    table.add_column("Value", overflow="fold")
    table.add_row("Operation", Text(operation.label))
    for key in ("organisation", "project", "environment"):
        table.add_row(key.title(), Text(redactor.text(str(operation.scope[key]))))
    table.add_row(
        "Proposed arguments",
        Text(
            json.dumps(redactor.data(operation.arguments), indent=2, ensure_ascii=True)
        ),
    )
    console.print(table)
    return Confirm.ask("Execute this exact change?", console=console, default=False)
