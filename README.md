# Voice agent with on-behalf-of (OBO): same agent, different documents per signed-in user

![Two-panel web UI: Amber and Billie ask the same questions and get different answers](docs/images/two-users-side-by-side.png)

*The same questions, asked as Amber (left) and Billie (right). Each answer comes only from the documents that person may
read: Amber gets the Q3 revenue but not the salary review date, Billie the reverse. Sign-in names are masked.*

A Microsoft Foundry **voice agent** answers questions about company documents. Every tool call runs **as the person who is
talking**, so two users asking the same question get different answers, decided by their own Azure RBAC on the documents.

- Amber (`AmberR@<your-tenant>.onmicrosoft.com`) can read **finance-docs** + **public-docs**
- Billie (`BillieV@<your-tenant>.onmicrosoft.com`) can read **hr-docs** + **public-docs**
- The document server and the agent have **no** document access of their own.

## Try it: two users side by side

Run it on this machine with `.\scripts\run-ui.ps1`, or deploy it to Azure App Service with `.\scripts\06-deploy-webui.ps1`,
which prints the site address when it is done.

1. Left panel: **Sign in** (pre-filled with Amber). Microsoft's sign-in page opens in the same tab; sign in and you land
   back on the page.
2. Right panel: **Sign in** as Billie. Both stay signed in, and the left conversation survives the round trip.
3. Each panel shows **Documents this user can read**, asked live from the document server with that user's own token.
4. Ask both the same question: click a sample question (answers appear as text in both panels), or type in a panel, or
   press **Talk** in one panel and speak.

The sample questions are grouped by the folder that holds the answer, so you can tell who should get one:

| Group | Ask | Amber | Billie |
|---|---|---|---|
| Everyone | "Who am I talking as?" | Amber Rodriguez | Billie Vester |
| Everyone | "How many training days does every employee get per year?" | five (PUB-1001) | five (PUB-1001) |
| Everyone | "When is the summer shutdown?" | 10 to 14 August 2026 (PUB-1002) | 10 to 14 August 2026 (PUB-1002) |
| Finance | "What is the projected Q3 revenue?" | EUR 48.2 million (FIN-7421) | not found, "may be restricted" |
| Finance | "What is the executive bonus pool?" | EUR 1.8 million (FIN-9055) | not found, "may be restricted" |
| HR | "What is the pay band for senior engineers?" | not found, "may be restricted" | EUR 78,000 to 96,000 (HR-3308) |
| HR | "How long does a performance improvement plan last?" | not found, "may be restricted" | 90 days, check-ins every two weeks (HR-5120) |
| HR | "When does the salary review close?" | not found, "may be restricted" | 30 April 2026 (HR-3308) |

The executive bonus pool sounds like an HR topic, but its document lives in the **finance-docs** folder, so Billie
(HR only) is correctly refused. To try your own questions, use words that appear in the documents: search is a keyword
match over each document's name and text, and only over the documents the signed-in user may read.

Tips: use headphones for voice (without them the microphone pauses while the agent speaks; with the checkbox ticked you
can interrupt it). Only one panel listens to the microphone at a time. If Microsoft signs you in as the wrong person,
use a private window. Tokens last about an hour: reload the page (it renews them) or sign in again. Closing the tab
forgets everything; nothing is stored on the server.

> The Foundry portal Playground is **not** a valid test of OBO: it does not attach the document tool or the user's
> token, so the agent has no document tools there.

## How it works

![How it works: the browser, relay, Foundry voice agent, MCP server and Blob Storage in a chain, with Entra ID issuing the tokens](docs/diagrams/components.svg)

Token **A** opens the voice session at Foundry, **B** authorizes the document tool, and **C** (obtained from B by the
MCP server through on-behalf-of) is what Azure Storage checks against the signed-in user's RBAC. The sequence diagrams,
the token table, the network view and the Entra setup are in **[docs/architecture.md](docs/architecture.md)**.

Why a relay: a browser cannot set the `Authorization` and `Foundry-Features` headers the voice endpoint needs. The relay is
stateless, holds no credentials, never logs tokens and never sends them back to the browser. The agent definition has no
tools; each session attaches the document tool together with the user's own token, so one agent serves everybody with
their own permissions. A denied, missing and unknown document look identical to the model ("restricted").

## What was tested here, and what was not

Tested (as the tenant admin, who has no document access of their own, and with stand-ins where noted):

- 18 unit tests for the document server and 18 for the web app (`cd webui; ..\.venv\Scripts\python.exe -m pytest`),
  including that tokens never reach the browser and that a stopped agent is not restarted by late tool results.
- Live OBO: with no RBAC the admin reads 0 of 6 documents; Reader on `public-docs` gave 2, plus `finance-docs` gave 4;
  revoking gave 0 again within about a minute. Same code and agent: only the user's RBAC changed.
- Real browser (Edge) against the local and the hosted site: typed questions, a **spoken** question through a fake
  microphone (speech-to-text, tool call with the user's token, spoken answer), text-only "Ask both", restricted
  information not revealed, one panel failing while the other keeps working.
- The real MSAL.js sign-in flow in the real page with Microsoft's endpoints replaced by a local stand-in: redirect round
  trip, two accounts in one tab, silent token renewal for the second resource, per-panel sign-out, reloads.
- Microsoft's real sign-in page accepts the local and hosted return addresses and honours the pre-filled user.

**Not tested:** signing in as Amber or Billie (I do not have their passwords), so Microsoft's real password step and
token hand-back; a physical microphone with speakers (echo handling); sessions longer than the token lifetime.
Voice agents and the `VoiceAgents` feature header are preview, and passing a document-tool token at session level follows
the Realtime/Voice Live MCP convention rather than a Foundry-specific guarantee.

## Where each piece lives

| Piece | Where | Here |
|---|---|---|
| Web UI and relay | Azure App Service (Linux, Python) | `webui/`, deployed by `scripts/06-deploy-webui.ps1` |
| Voice agent, model, instructions | Foundry portal or `azd` | `foundry/docs-voice-agent/azure.yaml` |
| App registrations, API scope, consent, sign-in pages | Entra admin center | `scripts/setup_entra.py` |
| Who can read which documents | Azure RBAC on blob containers | `scripts/02-user-access.ps1` |
| Who may talk to the agent | "Foundry Agent Consumer" on the project | `scripts/05-foundry-access.ps1` |

## Rebuild from scratch (order matters)

```powershell
copy scripts\config.local.example.ps1 scripts\config.local.ps1   # then edit it: your two test users (not committed)
.\scripts\01-azure-base.ps1                         # RG, VNet, private-endpoint storage, ACR, managed identity, ACA environment
.\.venv\Scripts\python.exe scripts\setup_entra.py   # needs a Global Administrator (tenant-wide consent)
.\scripts\02-user-access.ps1                        # document RBAC per user (also records the sign-in names for the UI)
.\scripts\03-deploy-mcp.ps1                         # build in ACR, create the container app
.\scripts\04-seed-docs.ps1                          # upload demo documents from inside the VNet (temporary write role)
cd foundry\docs-voice-agent                         # then, with $env:AZD_ALPHA_ENABLE_AGENTS_VOICE = "true"
azd provision --no-prompt                           # env already points at swedencentral / rg-voice-obo-demo (azd env set to change)
azd env set AZURE_AI_PROJECT_ENDPOINT (azd env get-value FOUNDRY_PROJECT_ENDPOINT)
azd deploy --no-prompt
cd ..\..; .\scripts\05-foundry-access.ps1           # records the Foundry project, lets the users connect
.\scripts\06-deploy-webui.ps1                       # web UI on App Service + its sign-in pages (rerun it after changing webui/)
```

Storage is private-endpoint only because the tenant's governance policy forces `publicNetworkAccess=Disabled`, so
documents are seeded and read from inside the VNet. The web tier is in **West Europe** because Linux B1 had no capacity
in Sweden Central when this was deployed (`$Cfg.WebLocation` in `scripts/config.ps1`); everything else is in Sweden Central.

## Command-line alternatives

`client/voice_client.py` talks to the same agent from a terminal (`--login-hint <user>` opens a browser sign-in; `--text`
and `--wav` need no microphone) and `scripts/mcp_smoke.py` checks the document server alone. Both can use your `az login`
account after `python scripts\setup_entra.py --cli-preauth` (remove it again with `--remove-cli-preauth`).
To see which identity the document server saw: `az containerapp logs show -n ca-docs-mcp -g rg-voice-obo-demo --tail 30`
(lines like `search oid=<user object id> hits=1 restricted=1`; document text and tokens are never logged).

## Cost and cleanup

Always on: one Container Apps replica (minimum 1, so tool discovery never hits a cold start), Container Registry, private
endpoint, Log Analytics, Application Insights and the **App Service plan (B1, about US$13 per month)**. The Foundry resource
has no model deployment (the realtime model is managed) and is billed by use. The site is public but useless without a
valid Microsoft sign-in: every call needs the user's own token and nothing is stored in it.

```powershell
$s = Get-Content .state.json -Raw | ConvertFrom-Json   # the names and IDs the scripts created
az webapp delete -n $s.webAppName -g rg-voice-obo-demo   # stop paying for the web tier only
az appservice plan delete -n asp-voice-obo-ui -g rg-voice-obo-demo --yes
az group delete -n rg-voice-obo-demo --yes               # everything, including Foundry
az ad app delete --id $s.serverAppId                     # voice-obo-docs-mcp-server
az ad app delete --id $s.clientAppId                     # voice-obo-test-client
```

## Troubleshooting

- Microsoft shows `AADSTS50011` (reply URL mismatch): `python scripts\setup_entra.py --spa-redirect https://<site>/ --spa-redirect https://<site>/redirect.html`
  (the deploy script already does this for the default site).
- "needs the 'Foundry Agent Consumer' role": run `scripts\05-foundry-access.ps1` for that user.
- Everything is "restricted" for a user who should have access: role assignments take about 1 to 5 minutes to apply.
- "could not load the document tools": the token was rejected or the document server is unreachable:
  `az containerapp logs show -n ca-docs-mcp -g rg-voice-obo-demo --tail 50`.
- The site is slow or down right after a deploy: the container needs about two minutes to start;
  `az webapp log tail -n <web-app-name> -g rg-voice-obo-demo` (the name is `webAppName` in `.state.json`).
