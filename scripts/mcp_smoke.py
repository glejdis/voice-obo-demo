"""Smoke-tests the deployed MCP server as a signed-in user and prints which demo documents that user can read.

Default: uses the Azure CLI's signed-in account (`az login`); this needs `python scripts/setup_entra.py --cli-preauth`
once. With --login-hint, opens a browser sign-in for that user through the demo client app instead (use this to try
the real Amber / Billie accounts).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

ROOT = Path(__file__).resolve().parent.parent
STATE = json.loads((ROOT / ".state.json").read_text(encoding="utf-8-sig"))


def token_from_cli(scope: str) -> str:
    az = shutil.which("az") or "az"
    result = subprocess.run(
        [az, "account", "get-access-token", "--scope", scope, "--query", "accessToken", "-o", "tsv"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        sys.exit(f"Azure CLI could not get a token for {scope}:\n{result.stderr[-600:]}")
    return result.stdout.strip()


def token_interactive(scope: str, login_hint: str) -> str:
    import msal

    app = msal.PublicClientApplication(
        STATE["clientAppId"], authority=f"https://login.microsoftonline.com/{STATE['tenantId']}"
    )
    result = app.acquire_token_interactive([scope], login_hint=login_hint, timeout=300)
    if "access_token" not in result:
        sys.exit(f"Sign-in failed: {result.get('error_description') or result}")
    return result["access_token"]


def text_of(result) -> str:
    return "".join(getattr(c, "text", "") for c in result.content)


async def run(args: argparse.Namespace) -> int:
    scope = f"api://{STATE['serverAppId']}/Documents.Read"
    token = token_interactive(scope, args.login_hint) if args.login_hint else token_from_cli(scope)

    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=60) as http:
        async with streamable_http_client(STATE["mcpUrl"], http_client=http) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()

                who = await session.call_tool("whoami", {})
                if who.isError:
                    print("whoami failed:", text_of(who))
                    return 1
                info = json.loads(text_of(who))
                print(f"Signed in as: {info['name']} <{info['username']}>  oid={info['object_id']}")

                listing = await session.call_tool("list_documents", {})
                if listing.isError:
                    print("list_documents failed:", text_of(listing))
                    return 1
                data = json.loads(text_of(listing))
                print(f"list_documents -> {len(data['sources'])} readable source(s), "
                      f"{data['restricted_sources']} restricted")
                for source in data["sources"]:
                    print(f"   {source['source']}: {', '.join(source['documents'])}")

                print("\nread_document, one by one (as this user):")
                readable = 0
                total = 0
                for folder in sorted((ROOT / "docs-sample").iterdir()):
                    for doc in sorted(folder.glob("*.txt")):
                        total += 1
                        res = await session.call_tool("read_document", {"source": folder.name, "document": doc.name})
                        ok = not res.isError
                        readable += ok
                        print(f"   {'ALLOWED' if ok else 'denied '}  {folder.name}/{doc.name}")

                for query in args.query:
                    res = await session.call_tool("search_documents", {"query": query})
                    if res.isError:
                        print(f"\nsearch '{query}' failed:", text_of(res))
                        continue
                    found = json.loads(text_of(res))
                    names = [f"{r['source']}/{r['document']}" for r in found["results"]]
                    print(f"\nsearch '{query}' -> {names or 'nothing'}  ({found['note']})")

                print(f"\n{readable} of {total} documents readable by this user.")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--login-hint", help="Sign in interactively as this user (e.g. AmberR@<tenant>) instead of the Azure CLI account.")
    parser.add_argument("--query", action="append", default=[], help="Also run search_documents with this query (repeatable).")
    sys.exit(asyncio.run(run(parser.parse_args())))


if __name__ == "__main__":
    main()
