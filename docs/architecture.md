# Architecture

One voice agent serves everyone. Every document call runs **as the person who is talking**, and Azure RBAC on the
documents decides what that person may read. Nothing between the browser and Storage can widen that decision.

## The pieces

![Components: the browser, relay, Foundry voice agent, MCP server and Blob Storage in a chain, with Entra ID issuing the tokens](diagrams/components.svg)

1. The browser signs the user in at Entra ID and receives tokens **A** and **B**.
2. It opens a WebSocket to the relay and sends A and B once; audio and text follow.
3. The relay opens the voice session at Foundry with A and attaches the document tool with B.
4. When the agent needs a document, Foundry calls the MCP server with B.
5. The MCP server exchanges B for token **C** at Entra ID (on-behalf-of).
6. It lists and reads blobs with C, so Storage applies the signed-in user's own RBAC.

The dotted line is the "documents this user can read" panel: the relay asks the MCP server `whoami` and `list_documents` with B.

| Token | Resource | Scope | Obtained by | Used for | Seen by |
|---|---|---|---|---|---|
| **A** | Foundry (`https://ai.azure.com`) | `user_impersonation` | Browser (MSAL.js) | Opening the voice session | Browser, relay, Foundry |
| **B** | The document API (the server app registration) | `Documents.Read` | Browser (MSAL.js) | Authorizing the document tool, and the access panel | Browser, relay, Foundry (it forwards B), MCP server |
| **C** | Azure Storage (`https://storage.azure.com`) | `user_impersonation` | MCP server, by exchanging B (OBO) | Listing and reading blobs | MCP server only, in memory |

Each token is good for one thing: B cannot be used against Storage or Foundry, and C never leaves the MCP server.
Tokens are sent in a request header or in the first WebSocket message, never in a URL, so they cannot end up in access logs.

| Component | Runs on | Job | Holds |
|---|---|---|---|
| Browser page (`webui/static/`) | The user's device | Signs users in with MSAL.js, one session per panel; captures the microphone and plays the answer | Tokens in the tab's sessionStorage, until the tab closes |
| Relay (`webui/`) | Azure App Service, West Europe | Opens the Foundry voice WebSocket (a browser cannot set its `Authorization` and `Foundry-Features` headers), attaches the document tool with B, turns Foundry events into small UI events, serves the access panel | Nothing persistent. Tokens stay in memory for the session; none is logged or sent back to the browser |
| Voice agent (`foundry/`) | Microsoft Foundry, Sweden Central, `gpt-realtime` | Hears and speaks, decides when to call a tool | Instructions only. No tools and no credentials: every session brings its own tool and token |
| MCP server (`mcp-server/`) | Azure Container Apps, Sweden Central, in a virtual network | Checks B, exchanges it for C, runs `whoami`, `list_documents`, `search_documents`, `read_document` | A managed identity with `AcrPull` only: no secret and no storage role |
| Documents | Azure Blob Storage, private endpoint only | Containers `finance-docs`, `hr-docs`, `public-docs` | Role assignments per user: *Storage Blob Data Reader* per container |
| Entra ID | Microsoft | Two app registrations; issues A, B and C | |

## Sign in and open a session

![Sequence: the user signs in, then the relay opens a voice session and the agent loads the document tools](diagrams/sequence-session.svg)

- Each panel signs a user in with the authorization code flow and PKCE (MSAL.js, full-page redirect). Two users can be signed in at once, one per panel.
- Tokens are requested silently when a session starts, so they are fresh. They last about an hour.
- The agent definition has **no tools**. The relay sends a `session.update` that attaches the MCP tool (`server_url`, and `authorization` set to the user's B). That is what lets one agent serve every user with their own permissions.
- The MCP server accepts a token only if its signature (Entra keys), issuer, tenant and audience match and it carries `Documents.Read` in `scp`. App-only tokens have no `scp` and are rejected. The check runs on every request, because the server keeps no session.

## Ask a question

![Sequence: one question, answered with the signed-in user's own permissions](diagrams/sequence-question.svg)

- Audio is 24 kHz 16-bit mono PCM in 100 ms chunks. A typed question is sent as a text item followed by `response.create`.
- The MCP server runs the **on-behalf-of** exchange. It authenticates to Entra as the server app with its managed identity (a federated credential, so no secret exists), presents B and receives C. MSAL caches the result per user, so repeated tool calls do not each call Entra.
- Storage checks C against the RBAC on every container. A container the user may not read returns 403, which the server counts as restricted and never reads. A denied, a missing and an unknown document look the same to the model, which only learns how many sources were restricted.
- Tool results reach the model only when the client asks for another response, so the relay sends `response.create` once all tool calls of a turn have completed.

## Where each decision is made

| Question | Decided by | How |
|---|---|---|
| May this person talk to the agent? | Foundry | Token A and the *Foundry Agent Consumer* role on the project |
| Is this a valid user token for the document API? | MCP server | Signature, issuer, tenant, audience, `Documents.Read` in `scp` |
| What may this person read? | **Azure Storage** | RBAC check of token C, per container |
| What does the agent learn about what it cannot read? | MCP server and agent instructions | One uniform "not found or no access" message plus a count of restricted sources; the instructions forbid guessing or confirming that a restricted document exists |

The MCP server holds no storage role, so it can read documents only through a user's C. A flaw in the server or a
manipulated agent still meets that user's RBAC at Storage. Foundry also sees B during a session, which is why B is
scoped to the document API alone.

## Identities: what is used and what is not

| Identity | Used here | Role |
|---|---|---|
| The signed-in user | Yes | A, B and C all represent this person, and Azure RBAC at Storage decides what they may read |
| Server app registration, with the managed identity behind its federated credential | Yes | The MCP server's own identity: performs the on-behalf-of exchange and holds no storage role |
| Foundry agent identity (Microsoft Entra Agent ID) | No | Foundry creates one per agent and a shared one per project. Here they hold no role assignments and no tool connection uses them |

This design is **on-behalf-of without agent identity**. The exchange (user token to Storage token) is done by our MCP
server, not by Foundry. Foundry only forwards the user's B: the relay attaches the tool to each session with B as its
`authorization`, so the tool is neither part of the agent definition nor a project connection, and none of Foundry's
tool authentication modes (agent identity, project managed identity, OAuth passthrough, user delegation) is involved.
The MCP server therefore sees only the user and never learns which agent called it. It also does not check which
client application obtained B (`azp`); pinning that to the web UI's app registration is a small hardening step that is
not done yet.

Foundry's built-in way to have both is user delegation with `AgentOnBehalfOfUser` (preview). The agent identity then
acts on behalf of the user, and the token the MCP server receives represents both. It requires the agent endpoint to
use the `AgentBlueprint` scheme, so clients sign in for the agent blueprint instead of for `https://ai.azure.com`
(token A), and the MCP tool becomes a project connection. The Foundry documentation does not say whether the voice
endpoint accepts a blueprint token, and this is not built or tested here. The MCP server would still do its own
exchange for the Storage hop.

## Where it runs

![Deployment: a public web app and MCP endpoint, with the storage account reachable only through a private endpoint](diagrams/deployment.svg)

Orange boxes are reachable from the internet, green ones only from inside Azure's private network.

- The **MCP endpoint is public on purpose**: Foundry reaches it over the internet, not through the virtual network. Token validation protects it, not network position.
- The **documents are never directly reachable**: public network access and shared-key access are disabled on the storage account (this tenant's governance policy forces the former), so the app reads them only through the private endpoint and only with a user's C.
- The one-shot job `job-seed-docs` uploads the sample documents from inside the virtual network. The managed identity holds *Storage Blob Data Contributor* only while it runs.
- The web tier is in West Europe because Linux B1 had no capacity in Sweden Central when this was deployed.

## Microsoft Entra setup

Created by `scripts/setup_entra.py`. Everything is consented tenant-wide, so users never see a consent prompt.

| Object | Key settings |
|---|---|
| **Client app** `voice-obo-test-client` (public client) | Signs users in for the web UI and the command line. SPA redirect URIs: the site root and `/redirect.html` (plus localhost for local runs). Delegated permissions: the server's `Documents.Read`, Foundry `user_impersonation`, Microsoft Graph `User.Read`, `openid`, `profile`, `offline_access` |
| **Server app** `voice-obo-docs-mcp-server` (the document API) | Application ID URI `api://<app id>`, access token version 2, delegated scope `Documents.Read`, client app pre-authorized. Permission to Azure Storage `user_impersonation` with admin consent: this is what lets the OBO exchange succeed. A **federated credential** trusts the managed identity, so there is no client secret |
| **Managed identity** `id-docs-mcp` | Attached to the container app. Role: `AcrPull` on the container registry |
| **Users** | *Storage Blob Data Reader* on their containers, *Foundry Agent Consumer* on the Foundry project |

## Code map

| Path | Responsibility |
|---|---|
| `webui/static/auth.js` | MSAL.js sign-in per panel, silent token requests |
| `webui/static/app.js`, `audio.js`, `capture-worklet.js` | Panels, sample questions, relay client, microphone and playback |
| `webui/app.py` | Starlette app: static files, security headers, `/ws` relay, `/api/access` |
| `webui/voice_relay.py` | Voice protocol: attach the MCP tool, follow-up `response.create`, event translation |
| `mcp-server/app/auth.py` | Validation of token B |
| `mcp-server/app/obo.py` | On-behalf-of exchange with the federated credential |
| `mcp-server/app/documents.py` | Blob access with the caller's token, search, uniform denial |
| `mcp-server/app/server.py` | The four MCP tools |
| `foundry/docs-voice-agent/azure.yaml` | Agent definition: model and instructions |
| `scripts/` | Provisioning (`01` to `06`), Entra setup, smoke test |

## Limits

Foundry voice agents and the `VoiceAgents` feature header are in preview, and attaching the document tool's token at
session level follows the Realtime / Voice Live convention. The README lists what was tested and what was not.

## Editing the diagrams

The diagrams are Mermaid sources in `docs/diagrams/*.mmd` (each file's header sets the look), with the rendered `.svg`
next to it. After editing a source, render it again:

```powershell
npx -y @mermaid-js/mermaid-cli -i docs/diagrams/components.mmd -o docs/diagrams/components.svg
```
