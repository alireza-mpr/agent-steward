// Smoke test: proves the Microsoft Graph Bicep extension can create
// an Entra object in this tenant. Safe to delete.
//
// Deploy (signed in with `az login`, the Azure subscription selected):
//   az group create --name rg-agent-steward --location australiaeast
//   az deployment group create --resource-group rg-agent-steward --template-file smoke-test.bicep

extension microsoftGraphV1

resource smokeGroup 'Microsoft.Graph/groups@v1.0' = {
  uniqueName: 'agentStewardSmoke'
  displayName: 'agent-steward-smoke'
  description: 'Smoke test for the Graph Bicep extension. Safe to delete.'
  mailEnabled: false
  mailNickname: 'agent-steward-smoke'
  securityEnabled: true
}

output groupObjectId string = smokeGroup.id
