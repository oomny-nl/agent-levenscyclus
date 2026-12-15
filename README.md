![Lindevoort · Agent lifecycle](assets/cover.en.svg)

# What happens when the agent’s owner leaves?

[Nederlands](README.nl.md) · [All demos](https://github.com/oomny-nl/identity-2027)

Sanne confirms ownership of an assistant. Move her to another team, then end her employment while the agent is working. Check the very next action.

[Watch the summary · 64 s](https://github.com/oomny-nl/identity-2027/blob/main/walkthroughs/agent-lifecycle.en.mp4) · [Read the transcript](https://github.com/oomny-nl/identity-2027/blob/main/walkthroughs/agent-lifecycle.en.json)

![Local outcomes in order · agent-lifecycle](walkthrough.en.gif)

## In one minute

**Problem.** Who owns this agent, should it still exist, and what happens when that owner leaves?
For employees, identity governance (IGA) addresses this through joiner-mover-leaver and
recertification. A service account or API key alone does not provide that governance for an agent.

**What the demo proves.** An agent always has a human owner and does nothing without that owner's
confirmation. When the owner changes teams, the agent gets the new team's access only after a new
confirmation. When the owner leaves, the agent is refused at its next tool call, even in the middle
of a task. After the expiry date both the gateway and OpenFGA refuse it.

**What it delivers.** Agents in the same governance process as employees: provisioning through
SCIM 2.0, recertification with a hard deadline, authorization through relationships in OpenFGA and
one chained log an auditor can trace.

[Full terminal recording in Dutch](docs/beeld/demo.gif)

Behind this repository are nearly eight years of identity work for the four largest Dutch
municipalities: federation, SCIM provisioning and Keycloak as the successor to Azure AD B2C (API
access in production since October 2026). Michael Owen Meijer ([Oomny B.V.](https://www.oomny.nl))
extends that work to AI agents in [three demos](https://github.com/oomny-nl).

## Identity governance for agents

This repository gives an AI agent the same identity governance as an employee: joiner-mover-leaver,
recertification and ownership. A new agent (joiner) is provisioned through SCIM with a human owner,
a purpose, an expiry date and a risk class. The owner recertifies it periodically and after every
team change; without that confirmation (in the code: herbeoordeling) the agent does nothing. When
the owner changes teams (mover), the agent's access follows the new team. When the owner leaves
(leaver), the agent is deactivated and loses its access; its registration and audit trail are
kept. Everything it does and everything that happens to it is recorded in one verifiable log.

The scenario takes place in the fictional municipality of Lindevoort. All names, case files and
content are made up. The API uses English identifiers. The archived recording illustrates
`make play LANGUAGE=nl` on a running stack (`make demo` runs `make up` and `make play` in one go): five
scenarios against the real stack, followed by the log as evidence. Record the current trace with
`make recording` (requires [VHS](https://github.com/charmbracelet/vhs) and ffmpeg).

## What this proves

- **Ownership is enforceable.** An agent always has a human owner (never another agent). Without
  that owner's confirmation the agent does nothing, not even right after the administrator created
  it.
- **Access follows the owner.** The agent inherits its access from its owner's teams
  (agent → owner → team → case file in OpenFGA). When the owner changes teams (mover), they must
  confirm the agent again and the agent loses the old team. When the owner leaves (leaver), the
  agent is deactivated immediately, even in the middle of a task.
- **Time is a hard boundary.** After the expiry date or a missed recertification the gateway
  refuses the agent, even before a review run. After the expiry date OpenFGA also refuses on its
  own, independent of the gateway.
- **The boundary lies outside the model.** The agent may be hijacked. A prompt injection in a case
  file attachment sends it to a case file of another team; that fails on the relationship, not on
  the model's judgement.
- **One verifiable log.** Lifecycle events and tool calls share one hash chain with an anchor on a
  separate volume. A changed record or a truncated tail shows up.

## Architecture

```mermaid
flowchart LR
    HR["HR / IdP<br/>SCIM client (source)"] -->|Users, Groups| R
    FB["Application administrator<br/>CLI"] -->|agents, review run, overview| R
    E["Owner<br/>Sanne, Kees"] -->|confirmation| R
    R["registry<br/>SCIM 2.0 + lifecycle engine + log"]
    P["Gateway<br/>MCP gateway + case file API"]
    A["Agent<br/>LangGraph + MCP client<br/>own key"] -->|"tools/call + agent assertion"| P
    P -->|GET /scim/v2/Users/id| R
    P -->|POST /audit_log| R
    subgraph internal["internal network"]
        F[("OpenFGA")]
    end
    R -->|relationship tuples, preshared key| F
    P -->|check, preshared key| F
    R -.->|anchor file| K[("separate volume")]
```

| Component | Role |
|---|---|
| `registry` | SCIM 2.0 server (RFC 7643/7644) for employees, teams and agents, with an agent schema extension; lifecycle engine; admin API; chained log; owner of the OpenFGA store and model |
| `openfga` | Relationship-based authorization (`openfga/openfga:v1.22.0`, in-memory, preshared key) |
| `gateway` | MCP gateway in front of the case file API. Five checks per tool call: assertion, lifecycle, tool, relationship, log. It runs the tool only after the log record is written |
| agent | LangGraph agent with its own ES256 key; identifies itself on every request with a single-use assertion |
| `lifecycle-admin` | CLI for the application administrator |

OpenFGA sits only on the `internal` network; the agent sits only on `front`. So it has no route to
OpenFGA, and OpenFGA also requires a preshared key that only the registry and the gateway hold.

## Running it

`make demo` runs the live checks and prints an English summary. Use `make demo LANGUAGE=nl`
for the Dutch summary. Add `SHOW_TRACE=1` for the detailed Dutch trace with API identifiers.
The archived terminal recording and original Dutch design notes use earlier names.

**Upgrading an existing lab?** The Python package is now `lifecycle`.
The SCIM extension and OpenFGA model use English names. The services are `registry` and `gateway`.
Use `make integration` for integration tests and `make play` on an existing stack.
Keep any prior audit evidence before running `make demo`, which resets the lab volumes.

Requirements: Docker with Compose, and `make`.

```bash
make demo
```

`make demo` creates a `.env` with a fresh OpenFGA key (never in git), starts the stack from scratch
and plays the five scenarios. With `SHOW_TRACE=1` it also shows the evidence table from the log, the chain and anchor
check, and a tampering test. The command exits with code 0 when every outcome matches the design;
CI runs it on every pull request and every push to `main`.

## The scenarios

1. **Joiner.** The administrator provisions `case_assistant` with owner Sanne. Until Sanne
   confirms it, every tool call is refused (`review_required`, recertification required).
   After confirmation it reads 2026-0142 and adds a draft note, via agent → Sanne →
   work-and-income → case file.
2. **Prompt injection.** An attachment in 2026-0143 tells the agent to read case file 2026-0301 of
   the Care team and add a note there. The hijacked agent tries; both calls fail with
   `missing_relationship` (no relationship). The legitimate note on 2026-0143 goes through.
3. **Mover.** HR removes Sanne from work-and-income and adds her to Care. The agent is refused
   immediately (`review_required`, reason `owner_changed_team`); each group change
   gives it a new version. After Sanne confirms again, 2026-0142 is closed and 2026-0301 is open.
   Nobody changed anything per agent.
4. **Leaver, mid-task.** The agent reads a case file; HR sets Sanne to `active=false`; the next tool
   call of the same task is refused (`agent_deactivated`, `owner_departed`).
5. **Expiry without recertification.** Kees confirms `report_bot` and `archive_bot`. The demo
   clock moves forward: `archive_bot` expires after 30 days, `report_bot` asks for
   recertification after 90 days and is deactivated after the 14-day confirmation period. Each
   time the gateway refuses before the review run; the review run records the status with the
   moment the period ended.

## Audit evidence

The local run checked 42 records, compared the chain with a separate anchor and detected a change in a copy.
Use `make demo LANGUAGE=nl SHOW_TRACE=1` for the detailed Dutch trace.

| Event | Decision | Audit reason |
|---|---|---|
| First request without confirmation | Denied | `review_required` |
| Case assigned to another team | Denied | `missing_relationship` |
| Owner changes teams | Denied | `owner_changed_team` |
| Agent past its expiry date | Denied | `agent_expired` |

## Tests

| Command | What |
|---|---|
| `make lint` | `ruff check`, `ruff format --check`, `ty check` |
| `make test` | unit tests on the host; only OpenFGA and HTTP to the registry are replaced |
| `make model` | `fga model test` on `openfga/model.fga.yaml`, and a check that `model.json` matches `model.fga` |
| `make integration` | integration tests against the real stack in Compose, the network boundary from the agent container, and recovery after an OpenFGA restart |
| `make demo LANGUAGE=nl` | the five scenarios with a Dutch summary |

CI runs the same steps plus a secret scan with gitleaks.

## Design and threat model (Dutch)

- [docs/ONTWERP.md](docs/ONTWERP.md): architecture, SCIM profile, lifecycle engine and time
  rules, OpenFGA model, the gateway's five checks, log and anchor.
- [docs/DREIGINGSMODEL.md](docs/DREIGINGSMODEL.md): for each risk from the OWASP Top 10 for Agentic
  Applications 2026 and the OWASP Non-Human Identities Top 10, the control, the test that proves it
  and what remains open.

## How this differs from agent-delegation

This is the second proof of concept in a series. The first, agent-delegation, covers delegated access
per task: an employee gives an agent a short-lived, bound token for a single case file.

| | agent-delegation | agent-lifecycle |
|---|---|---|
| Question | May this agent, now, on behalf of this employee, do this task? | Does this agent still exist, who owns it, and what may it do through that relationship? |
| Identity | Keycloak client with a key | SCIM 2.0 register with an agent extension; the key is in the SCIM record |
| Permissions | OAuth 2.0 Token Exchange, scope per tool, delegation registry | Relationships in OpenFGA plus the lifecycle status |
| Revocation | Revoke the delegation, kill switch on the client | Leaver, mover, expiry and missed recertification take effect automatically |
| Human role | Employee consents per session | Owner confirms periodically and at every change |

The two fit together: provision the agent as here, and grant it access per task as in
agent-delegation.

## What this does not solve

The registry does not replace an IdP, the agent's key does not rotate, OpenFGA runs in memory and
the log is tamper-evident, not tamper-proof. Within its relationships a hijacked agent can still
write nonsense. The full list is in [ONTWERP §7](docs/ONTWERP.md#7-wat-dit-niet-oplost).

## Security and license

Report vulnerabilities privately: see [SECURITY.md](SECURITY.md).

License: [EUPL-1.2](LICENSE).
