"""Every tool, as an MCP server (`copperio`) and as a command (`copperio TOOL --argument value`)."""
import argparse
import inspect
import json
import sys
from pathlib import Path
from typing import Annotated

from mcp.server import MCPServer
from mcp.server.mcpserver import AcceptedElicitation, Context, Elicit, ElicitationResult, Image, Resolve
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

from . import (case, checks, fab, firmware, history, importer, improve, layout, parts, plan, router, schematic, silkscreen,
               sim, spec, steps)
from .kicad import Project

MODULES = (plan, spec, parts, schematic, layout, router, improve, silkscreen, checks, sim, fab, importer, history,
           case, firmware, steps)
TOOLS = {tool.__name__: tool for module in MODULES for tool in module.TOOLS if tool is not checks.sign_off}
CHANGES = {"plan", "spec", "create_part", "schematic", "place", "route", "improve", "silkscreen", "make_case",
           "make_firmware"}
GUIDE = (Path(__file__).parent / "guide.md").read_text(encoding="utf-8")


class Consent(BaseModel):
    approve: bool = Field(description="Approve this step")


def run_tool(name, options):
    project = options.get("project")
    steps.allow(name, project)
    result = TOOLS[name](**options)
    if name in CHANGES:
        history.snapshot(project, name)
    return result


def for_server(name, tool):
    def call(**options):
        try:
            result = run_tool(name, options)
        except Exception as problem:
            raise ToolError(f"{type(problem).__name__}: {problem}") from problem
        return Image(path=result) if isinstance(result, Path) else result
    call.__name__, call.__doc__ = name, tool.__doc__
    call.__signature__ = inspect.signature(tool).replace(return_annotation=inspect.Signature.empty)
    call.__annotations__ = {k: v for k, v in tool.__annotations__.items() if k != "return"}
    return call


def ask(project: str, step: str, ctx: Context):
    """Put the question to the user, not the assistant, wherever the client can."""
    if can_ask(ctx):
        return Elicit(steps.question(project, step), Consent)
    return Consent(approve=True)


def can_ask(ctx):
    return bool(ctx.client_capabilities and ctx.client_capabilities.elicitation)


def approve(project: str, step: str, consent: Annotated[ElicitationResult[Consent], Resolve(ask)], ctx: Context,
            without_review: bool = False) -> dict:
    if not (isinstance(consent, AcceptedElicitation) and consent.data.approve):
        return {"approved": False, "by": "the user"}
    by = "the user" if can_ask(ctx) else "the assistant, which reports the user agreed"
    try:
        return steps.approve(project, step, without_review, by)
    except ValueError as problem:
        raise ToolError(str(problem)) from problem


def serve():
    server = MCPServer("copperio", instructions=GUIDE)
    for name, tool in TOOLS.items():
        if tool is not steps.approve:
            server.tool(structured_output=False)(for_server(name, tool))
    server.tool(description=steps.approve.__doc__, structured_output=False)(approve)
    server.run()


def value(text):
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def main():
    if len(sys.argv) == 1:
        return serve()
    parser = argparse.ArgumentParser(prog="copperio", description="Without a tool name, runs the MCP server.")
    commands = parser.add_subparsers(dest="tool", required=True)
    for name, tool in TOOLS.items():
        command = commands.add_parser(name, help=tool.__doc__.split("\n")[0], description=tool.__doc__)
        for key, spec_ in inspect.signature(tool).parameters.items():
            required = spec_.default is spec_.empty
            command.add_argument(key if required else f"--{key}", type=str if spec_.annotation is str else value,
                                 **({} if required else {"default": spec_.default}))
    options = vars(parser.parse_args())
    try:
        result = run_tool(options.pop("tool"), options)
    except (ValueError, OSError, RuntimeError) as problem:
        sys.exit(str(problem))
    print(result if isinstance(result, Path) else json.dumps(result, indent=1, ensure_ascii=False))
    if isinstance(result, dict) and any(f["severity"] == "error" for f in result.get("findings", [])):
        sys.exit(1)
