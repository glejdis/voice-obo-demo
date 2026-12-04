"""Creates (or updates) the two Entra app registrations for the voice OBO demo. Safe to rerun.

Server app  : the MCP server's API. Exposes the Documents.Read delegated scope, is allowed to call
              Azure Storage on behalf of the signed-in user (OBO), and authenticates with a federated
              credential backed by the container app's managed identity (no secret).
Client app  : public client used by the sign-in voice clients (command line and web UI). Allowed to request the
              server scope and the Microsoft Foundry (https://ai.azure.com) delegated permission. The web UI's
              redirect pages are added with --spa-redirect.

Uses the signed-in Azure CLI account (a Global Administrator is needed for the tenant-wide consent).
"""
import argparse
import json
import pathlib
import time
import uuid

import requests
from azure.identity import AzureCliCredential

STATE_FILE = pathlib.Path(__file__).resolve().parents[1] / ".state.json"
GRAPH = "https://graph.microsoft.com/v1.0"

STORAGE_APP_ID = "e406a681-f3d4-42a8-90b6-c2b029497af1"
FOUNDRY_APP_ID = "18a66f5f-dbdf-4c17-9dd7-1634712a9cbe"  # Azure Machine Learning Services = https://ai.azure.com
GRAPH_APP_ID = "00000003-0000-0000-c000-000000000000"
AZURE_CLI_APP_ID = "04b07795-8ddb-461a-bbee-02f9e1bf7b46"

SERVER_NAME = "voice-obo-docs-mcp-server"
CLIENT_NAME = "voice-obo-test-client"
SCOPE = "Documents.Read"

_credential = AzureCliCredential()


class GraphError(Exception):
    def __init__(self, status, text):
        super().__init__(f"Graph {status}: {text[:400]}")
        self.status = status


def graph(method, path, **kwargs):
    token = _credential.get_token("https://graph.microsoft.com/.default").token
    response = requests.request(
        method, f"{GRAPH}{path}", headers={"Authorization": f"Bearer {token}"}, timeout=60, **kwargs
    )
    if response.status_code >= 400:
        raise GraphError(response.status_code, response.text)
    return response.json() if response.content else {}


def retry(fn, tries=10, delay=6):
    for attempt in range(tries):
        try:
            return fn()
        except GraphError as error:
            if attempt == tries - 1 or error.status not in (400, 404):
                raise
            time.sleep(delay)


def load_state():
    return json.loads(STATE_FILE.read_text(encoding="utf-8-sig")) if STATE_FILE.exists() else {}


def save_state(**values):
    state = load_state()
    state.update(values)
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def find_app(name):
    items = graph("GET", "/applications", params={"$filter": f"displayName eq '{name}'"})["value"]
    return items[0] if items else None


def ensure_sp(app_id):
    items = graph("GET", "/servicePrincipals", params={"$filter": f"appId eq '{app_id}'"})["value"]
    if items:
        return items[0]
    return retry(lambda: graph("POST", "/servicePrincipals", json={"appId": app_id}))


def sp_scope_id(sp, value):
    for scope in sp["oauth2PermissionScopes"]:
        if scope["value"] == value:
            return scope["id"]
    raise RuntimeError(f"scope {value} not found on {sp['displayName']}")


def ensure_grant(client_sp_id, resource_sp_id, scope):
    existing = graph(
        "GET",
        "/oauth2PermissionGrants",
        params={"$filter": f"clientId eq '{client_sp_id}' and resourceId eq '{resource_sp_id}'"},
    )["value"]
    if existing:
        merged = " ".join(sorted(set(existing[0]["scope"].split()) | set(scope.split())))
        graph("PATCH", f"/oauth2PermissionGrants/{existing[0]['id']}", json={"scope": merged})
        return
    retry(
        lambda: graph(
            "POST",
            "/oauth2PermissionGrants",
            json={"clientId": client_sp_id, "consentType": "AllPrincipals", "resourceId": resource_sp_id, "scope": scope},
        )
    )


def set_preauthorized(server_object_id, scope_id, app_ids):
    graph(
        "PATCH",
        f"/applications/{server_object_id}",
        json={"api": {"preAuthorizedApplications": [{"appId": a, "delegatedPermissionIds": [scope_id]} for a in app_ids]}},
    )


def setup(include_cli_preauth):
    state = load_state()
    tenant_id = state["tenantId"]

    storage_sp = ensure_sp(STORAGE_APP_ID)
    foundry_sp = ensure_sp(FOUNDRY_APP_ID)
    graph_sp = ensure_sp(GRAPH_APP_ID)
    storage_scope = sp_scope_id(storage_sp, "user_impersonation")
    foundry_scope = sp_scope_id(foundry_sp, "user_impersonation")
    graph_scopes = ["User.Read", "openid", "profile", "offline_access"]  # basic sign-in: granted up front so users see no prompt
    graph_access = [{"id": sp_scope_id(graph_sp, name), "type": "Scope"} for name in graph_scopes]

    # ---- server app --------------------------------------------------------------------------
    server = find_app(SERVER_NAME) or graph(
        "POST", "/applications", json={"displayName": SERVER_NAME, "signInAudience": "AzureADMyOrg"}
    )
    server_app_id = server["appId"]
    existing_scopes = {s["value"]: s["id"] for s in (server.get("api") or {}).get("oauth2PermissionScopes", [])}
    scope_id = existing_scopes.get(SCOPE) or str(uuid.uuid4())
    graph(
        "PATCH",
        f"/applications/{server['id']}",
        json={
            "identifierUris": [f"api://{server_app_id}"],
            "requiredResourceAccess": [
                {"resourceAppId": STORAGE_APP_ID, "resourceAccess": [{"id": storage_scope, "type": "Scope"}]}
            ],
            "api": {
                "requestedAccessTokenVersion": 2,
                "oauth2PermissionScopes": [
                    {
                        "id": scope_id,
                        "value": SCOPE,
                        "type": "User",
                        "isEnabled": True,
                        "adminConsentDisplayName": "Read documents as the signed-in user",
                        "adminConsentDescription": "Lets the app read the documents the signed-in user can access.",
                        "userConsentDisplayName": "Read documents you can access",
                        "userConsentDescription": "Lets the app read the documents you can access.",
                    }
                ],
            },
        },
    )
    server_sp = ensure_sp(server_app_id)

    # ---- client app --------------------------------------------------------------------------
    client_body = {
        "displayName": CLIENT_NAME,
        "signInAudience": "AzureADMyOrg",
        "isFallbackPublicClient": True,
        "publicClient": {"redirectUris": ["http://localhost"]},
        "requiredResourceAccess": [
            {"resourceAppId": server_app_id, "resourceAccess": [{"id": scope_id, "type": "Scope"}]},
            {"resourceAppId": FOUNDRY_APP_ID, "resourceAccess": [{"id": foundry_scope, "type": "Scope"}]},
            {"resourceAppId": GRAPH_APP_ID, "resourceAccess": graph_access},
        ],
    }
    client = find_app(CLIENT_NAME)
    if client:
        graph("PATCH", f"/applications/{client['id']}", json=client_body)
    else:
        client = graph("POST", "/applications", json=client_body)
    client_sp = ensure_sp(client["appId"])

    # ---- pre-authorization and tenant-wide (admin) consent -----------------------------------
    preauthorized = [client["appId"]] + ([AZURE_CLI_APP_ID] if include_cli_preauth else [])
    retry(lambda: set_preauthorized(server["id"], scope_id, preauthorized))
    ensure_grant(client_sp["id"], server_sp["id"], SCOPE)
    ensure_grant(client_sp["id"], foundry_sp["id"], "user_impersonation")
    ensure_grant(client_sp["id"], graph_sp["id"], " ".join(graph_scopes))
    ensure_grant(server_sp["id"], storage_sp["id"], "user_impersonation")  # lets the server do OBO to Storage

    # ---- federated credential: the managed identity authenticates the server app ------------
    existing = graph("GET", f"/applications/{server['id']}/federatedIdentityCredentials")["value"]
    if not any(c["name"] == "docs-mcp-uami" for c in existing):
        graph(
            "POST",
            f"/applications/{server['id']}/federatedIdentityCredentials",
            json={
                "name": "docs-mcp-uami",
                "issuer": f"https://login.microsoftonline.com/{tenant_id}/v2.0",
                "subject": state["identityPrincipalId"],
                "audiences": ["api://AzureADTokenExchange"],
                "description": "Container app managed identity",
            },
        )

    save_state(
        serverAppId=server_app_id,
        serverObjectId=server["id"],
        serverScopeId=scope_id,
        clientAppId=client["appId"],
        clientObjectId=client["id"],
        cliPreauthorized=include_cli_preauth,
    )
    print(json.dumps({"serverAppId": server_app_id, "clientAppId": client["appId"], "scope": f"api://{server_app_id}/{SCOPE}"}))


def remove_cli_preauth():
    state = load_state()
    set_preauthorized(state["serverObjectId"], state["serverScopeId"], [state["clientAppId"]])
    save_state(cliPreauthorized=False)
    print("Azure CLI pre-authorization removed")


def add_spa_redirects(uris):
    """Registers the web UI's sign-in redirect pages on the client app (single-page-app platform, for MSAL.js popups)."""
    state = load_state()
    path = f"/applications/{state['clientObjectId']}"
    current = (graph("GET", path, params={"$select": "spa"}).get("spa") or {}).get("redirectUris", [])
    merged = sorted(set(current) | set(uris))
    graph("PATCH", path, json={"spa": {"redirectUris": merged}})
    print(json.dumps({"spaRedirectUris": merged}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--cli-preauth",
        action="store_true",
        help="also pre-authorize the Azure CLI so `az login` users can test headlessly "
        "(scripts/mcp_smoke.py, or client/voice_client.py without --login-hint)",
    )
    parser.add_argument("--remove-cli-preauth", action="store_true", help="remove the Azure CLI pre-authorization again")
    parser.add_argument(
        "--spa-redirect", action="append", metavar="URL",
        help="add a web UI sign-in redirect page (e.g. https://<site>/redirect.html); repeatable, keeps existing ones",
    )
    args = parser.parse_args()
    if args.remove_cli_preauth:
        remove_cli_preauth()
    elif args.spa_redirect:
        add_spa_redirects(args.spa_redirect)
    else:
        setup(include_cli_preauth=args.cli_preauth)
