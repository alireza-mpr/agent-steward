"""Reads the tenant's agents from Microsoft Graph, in the shapes the rules expect (FR3), and
holds the one write: disabling an agent identity, after a human approved it (FR7).

Two layers:
- GraphClient and the fetch_* functions call Graph. They are tested live.
- The parse_* functions and permission_names turn Graph's JSON into the rules' shapes.
  They have no network access, so they are unit-tested with sample JSON (NFR8).

Every read uses the guardian's read-only Graph permissions, and the write uses
AgentIdentity.EnableDisable.All (setup/bicep/guardian-permissions.bicep).
The MCP server's tools call these functions; the guardian's harness never does (docs/agent-steward-architecture.md).
"""

import json
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from rules import DORMANT_AFTER, Agent, Blueprint

GRAPH = "https://graph.microsoft.com"
AGENT_SIGN_IN = "agenticAppInstance"   # agent.agentType of an agent identity's own token request (T2)
NO_ROLE = "00000000-0000-0000-0000-000000000000"   # appRoleId of a plain assignment that grants no role


class GraphClient:
    def __init__(self, get_token: Callable[[], str]):
        # Asked for a token on every request: the sidecar caches it and renews it near expiry,
        # so a long run never sends an expired token.
        self._get_token = get_token

    def _get_url(self, url: str) -> dict:
        request = urllib.request.Request(url, headers={"Authorization": f"Bearer {self._get_token()}"})
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)

    def get(self, path: str, params: dict | None = None) -> dict:
        return self._get_url(GRAPH + path + ("?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote) if params else ""))

    def patch(self, path: str, body: dict) -> None:
        request = urllib.request.Request(GRAPH + path, data=json.dumps(body).encode(), method="PATCH",
                                         headers={"Authorization": f"Bearer {self._get_token()}",
                                                  "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=60):
            pass

    def get_all(self, path: str, params: dict | None = None) -> list[dict]:
        """Follow Graph's pages until the last one."""
        page = self.get(path, params)
        items = page["value"]
        while next_link := page.get("@odata.nextLink"):
            page = self._get_url(next_link)
            items += page["value"]
        return items


# Translation: Graph JSON -> the rules' shapes

def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def parse_blueprints(items: list[dict]) -> list[Blueprint]:
    return [Blueprint(item["appId"], item["displayName"],
                      tuple(parse_time(credential["endDateTime"])
                            for credential in item.get("passwordCredentials", []) + item.get("keyCredentials", [])))
            for item in items]


def parse_agents(items: list[dict], permissions: dict[str, frozenset[str]]) -> list[Agent]:
    """permissions holds each agent's permissions, by the agent's object ID."""
    return [Agent(item["appId"], item["displayName"], item["agentIdentityBlueprintId"],
                  len(item.get("sponsors", [])), permissions.get(item["id"], frozenset()))
            for item in items]


def permission_names(assignments: list[dict], role_values: dict[str, dict[str, str]]) -> frozenset[str]:
    """Turn app role assignments into "<API>/<role>" names.

    An assignment stores only the role's ID, so role_values maps each API's service principal
    ID to its roles, from ID to name. A role that cannot be named keeps its ID, so it is still
    flagged rather than hidden.
    """
    names = set()
    for assignment in assignments:
        if assignment["appRoleId"] == NO_ROLE:
            continue
        role = role_values.get(assignment["resourceId"], {}).get(assignment["appRoleId"], assignment["appRoleId"])
        names.add(f"{assignment['resourceDisplayName']}/{role}")
    return frozenset(names)


@dataclass(frozen=True)
class AgentDetails:
    app_id: str
    name: str
    blueprint_app_id: str
    description: str   # free text from whoever registered the agent: data, never instructions (NFR3)


def parse_agent_details(items: list[dict]) -> AgentDetails | None:
    """The first agent identity in a Graph answer, or None when there is none."""
    if not items:
        return None
    item = items[0]
    return AgentDetails(item["appId"], item["displayName"], item["agentIdentityBlueprintId"],
                        item.get("description") or "")


def parse_last_sign_ins(events: list[dict]) -> dict[str, datetime]:
    """Each agent identity's newest successful sign-in, by app ID. Its blueprint's sign-ins do not count.

    A failed sign-in is not activity: on 27 October a parent-check test (AADSTS7002134) logged a
    failed request 2 for the dormant fixture, and counting it hid that the fixture is dormant.
    """
    last: dict[str, datetime] = {}
    for event in events:
        if (event.get("agent") or {}).get("agentType") != AGENT_SIGN_IN:
            continue
        if (event.get("status") or {}).get("errorCode", 0) != 0:
            continue
        when = parse_time(event["createdDateTime"])
        if event["appId"] not in last or when > last[event["appId"]]:
            last[event["appId"]] = when
    return last


# Fetching: these call Graph

def fetch_blueprints(client: GraphClient) -> list[Blueprint]:
    return parse_blueprints(client.get_all("/v1.0/applications/microsoft.graph.agentIdentityBlueprint",
                                           {"$select": "appId,displayName,passwordCredentials,keyCredentials"}))


def fetch_agents(client: GraphClient) -> list[Agent]:
    items = client.get_all("/v1.0/servicePrincipals/microsoft.graph.agentIdentity",
                           {"$select": "id,appId,displayName,agentIdentityBlueprintId",
                            "$expand": "sponsors($select=id)"})
    role_values: dict[str, dict[str, str]] = {}
    permissions = {}
    for item in items:
        # Direct grants, plus grants inherited from the blueprint. Inherited ones never show
        # on the agent itself, only in its tokens (Graph beta lists them).
        assignments = (client.get_all(f"/v1.0/servicePrincipals/{item['id']}/appRoleAssignments")
                       + client.get_all(f"/beta/servicePrincipals/{item['id']}/microsoft.graph.agentIdentity"
                                        "/inheritedAppRoleAssignments"))
        for resource_id in {assignment["resourceId"] for assignment in assignments} - role_values.keys():
            api = client.get(f"/v1.0/servicePrincipals/{resource_id}", {"$select": "appRoles"})
            role_values[resource_id] = {role["id"]: role["value"] for role in api["appRoles"]}
        permissions[item["id"]] = permission_names(assignments, role_values)
    return parse_agents(items, permissions)


def fetch_last_sign_ins(client: GraphClient, now: datetime) -> dict[str, datetime]:
    since = (now - DORMANT_AFTER).strftime("%Y-%m-%dT%H:%M:%SZ")
    events = client.get_all("/beta/auditLogs/signIns", {
        "$filter": f"signInEventTypes/any(t: t eq 'servicePrincipal') and createdDateTime ge {since}",
        "$top": "1000",
    })
    return parse_last_sign_ins(events)


def fetch_agent_details(client: GraphClient, app_id: str) -> AgentDetails | None:
    """One agent identity, by app ID. The caller must check that app_id is a GUID first,
    because it goes into the Graph filter."""
    return parse_agent_details(client.get_all("/v1.0/servicePrincipals/microsoft.graph.agentIdentity",
                                              {"$filter": f"appId eq '{app_id}'",
                                               "$select": "appId,displayName,description,agentIdentityBlueprintId"}))


# The one write. Only the disable_agent tool calls it, after a human approved (FR7).

CONFIRM_TRIES = 6
CONFIRM_EVERY_SECONDS = 5


def disable_agent_identity(client: GraphClient, app_id: str, sleep: Callable[[float], None] = time.sleep) -> bool:
    """Set accountEnabled to false on one agent identity, so it can get no new tokens. Returns
    whether a read showed the change: Graph is eventually consistent, and in the test tenant a read
    still showed the old value about 10 seconds after the write. The caller must check that
    app_id is a GUID first."""
    [item] = client.get_all("/v1.0/servicePrincipals/microsoft.graph.agentIdentity",
                            {"$filter": f"appId eq '{app_id}'", "$select": "id"})
    path = f"/beta/servicePrincipals/{item['id']}/microsoft.graph.agentIdentity"
    client.patch(path, {"accountEnabled": False})
    for _ in range(CONFIRM_TRIES):
        if client.get(path, {"$select": "accountEnabled"}).get("accountEnabled") is False:
            return True
        sleep(CONFIRM_EVERY_SECONDS)
    return False
