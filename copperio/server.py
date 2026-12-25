"""Every tool, as an MCP server (`copperio`) and as a command (`copperio TOOL --argument value`)."""
import argparse
import inspect
import json
import sys
from pathlib import Path

from mcp.server import MCPServer
from mcp.server.mcpserver import Image

from . import case, checks, fab, firmware, history, importer, layout, parts, router, schematic, sim, spec

MODULES = (spec, parts, schematic, layout, router, checks, sim, fab, importer, history, case, firmware)
TOOLS = {tool.__name__: tool for module in MODULES for tool in module.TOOLS}
GUIDE = (Path(__file__).parent / "guide.md").read_text(encoding="utf-8")


def with_images(tool):
    """MCP clients see the picture; the command line prints its path."""
    def call(*args, **kwargs):
        result = tool(*args, **kwargs)
        return Image(path=result) if isinstance(result, Path) else result
    call.__name__, call.__doc__ = tool.__name__, tool.__doc__
    call.__signature__ = inspect.signature(tool).replace(return_annotation=inspect.Signature.empty)
    call.__annotations__ = {k: v for k, v in tool.__annotations__.items() if k != "return"}
    return call


def serve():
    server = MCPServer("copperio", instructions=GUIDE)
    for tool in TOOLS.values():
        server.tool(structured_output=False)(with_images(tool))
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
        for key, spec in inspect.signature(tool).parameters.items():
            required = spec.default is spec.empty
            command.add_argument(key if required else f"--{key}", type=str if spec.annotation is str else value,
                                 **({} if required else {"default": spec.default}))
    options = vars(parser.parse_args())
    result = TOOLS[options.pop("tool")](**options)
    print(result if isinstance(result, Path) else json.dumps(result, indent=1, ensure_ascii=False))
    if isinstance(result, dict) and any(f["severity"] == "error" for f in result.get("findings", [])):
        sys.exit(1)
