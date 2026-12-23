// Ticketing app infrastructure for one environment (staging or production).
// Deploy at resource-group scope: one resource group per environment.
//
//   az deployment group what-if -g <rg> -f infra/main.bicep -p infra/staging.bicepparam
//
// See infra/README.md for the bootstrap order and docs/plan.md for the design.

targetScope = 'resourceGroup'

@allowed(['staging', 'production'])
param environmentName string

param location string = resourceGroup().location

@maxLength(9)
@description('Short name used in resource names. Max 9 characters (Key Vault names are capped at 24).')
param prefix string = 'ticketing'

// ---- What to deploy ---------------------------------------------------------

@description('Full image reference, e.g. <acr>.azurecr.io/ticketing:<sha>. Empty creates the platform only (network, database, storage, vault, registry, monitoring), which is the first deploy because the registry has no image yet. Setting it deploys the apps and the migrate job.')
param image string = ''

@description('Second app (APP_ROLE=public) that serves only the Graph webhook, the emailed approval links and /health, on an address open to the internet. The app mounts only those routes in this mode (app/main.py), so it cannot serve the agent console.')
param deployPublicApp bool = false

@description('Background worker (python -m app.worker): the Teams posts, presence checks, mail and the heartbeat. One replica, no ingress.')
param deployWorker bool = false

// ---- Access -----------------------------------------------------------------

@description('Write the role assignments (each app identity to the registry, its own vault secrets and storage). The deploy workflow sets false: its identity has Contributor only, so a person with Owner runs the template with true whenever an identity or a secret is added (infra/README.md, "Role assignments").')
param assignRoles bool = true

@minLength(1)
@description('Office and VPN ranges allowed to reach the web app, e.g. ["203.0.113.0/24"]. Required, so nobody opens the agent console to the internet by leaving it out. To really allow everyone (a staging test), say so with "0.0.0.0/0".')
param webAllowedCidrs array

@description('Where the WEB app (agent console) is reached, e.g. https://tickets.example.org. Empty uses the generated Azure URL. Becomes WEB_BASE_URL and the Entra redirect address.')
param webAppBaseUrl string = ''

@description('Where the PUBLIC app is reached, e.g. https://respond.example.org. Empty uses the generated Azure URL. Becomes PUBLIC_BASE_URL, which the emailed approval link is built on.')
param publicAppBaseUrl string = ''

// ---- Sizing -----------------------------------------------------------------

param postgresSku string = 'Standard_B1ms'
param postgresTier string = 'Burstable'
param postgresStorageGb int = 32
@minValue(7)
@maxValue(35)
param postgresBackupRetentionDays int = 7
@allowed(['Disabled', 'ZoneRedundant'])
param postgresHighAvailability string = 'Disabled'

@allowed(['Standard_LRS', 'Standard_ZRS', 'Standard_GRS', 'Standard_GZRS'])
param storageSku string = 'Standard_ZRS'
@description('Days after creation before an attachment moves to the cool storage tier (never deleted). Set a small value in a throwaway deployment to prove the policy on staging.')
@minValue(1)
param attachmentsCoolAfterDays int = 365

param webMinReplicas int = 1
param webMaxReplicas int = 2
@description('uvicorn processes per replica. Size with the container CPU below.')
param uvicornWorkers int = 2

param logRetentionDays int = 30
@description('Daily ingestion cap for Log Analytics in GB. -1 for no cap.')
param logDailyCapGb int = 1
// Share of traces Application Insights keeps (above 0, at most 1); lower it to cut ingestion. 1.0 keeps everything.
param appInsightsSamplingRatio string = '1.0'

param purgeProtection bool = false

// ---- Application settings (non-secret) -------------------------------------

@description('Where database alerts go. Required: there is no default, so a missing value fails the deploy instead of sending alerts to a dead address.')
param alertEmail string
param ssoTenantId string = ''
param ssoClientId string = ''
param graphTenantId string = ''
param graphClientId string = ''
param graphSharedMailbox string = ''
param superAdminEmails string = ''

@description('Worker keeps the Graph change-notification subscription alive (phase 3C). Needs the public app, whose webhook address it registers, and the Graph settings.')
param graphSubscriptionEnabled bool = false
@description('Worker re-reads the mailbox to find mail whose notification was missed (phase 3C).')
param mailCatchUpEnabled bool = false
@description('Worker turns fetched mail into replies and tickets (phase 3B).')
param inboundEnabled bool = false

@allowed(['off', 'graph'])
@description('Whether the worker sends email from the shared mailbox through Graph (phase 3D). graph needs the Graph tenant, client and secret and GRAPH_SHARED_MAILBOX, with Mail.Send granted in Entra and limited to that mailbox. (The app also has a dev mode; it only works in the dev environment and is not allowed here.)')
param mailSending string = 'off'

@description('Teams channel post for each new ticket (phase 2D). The webhook URL secret is also needed, or posts wait in the outbox.')
param teamsNewTicketEnabled bool = false
@description('Also copy an unread notification to Teams after the delay each person has set (phase 2C-ii). Uses the same webhook URL.')
param teamsNotificationsEnabled bool = false
@description('Worker marks agents who are out of office from Graph presence (phase 2E). Needs the Graph settings and the Presence.Read.All and User.Read.All application permissions, granted in Entra.')
param presenceEnabled bool = false
@description('Worker reads requesters\' Outlook mailbox time zones from Graph (needs the MailboxSettings.Read application permission, which cannot be scoped to the shared mailbox). Off by default; a later feature.')
param mailboxTimeZonesEnabled bool = false
@description('Worker runs the nightly Entra accountEnabled check (phase 6B) and makes agents whose account is disabled or deleted inactive. Needs the Graph settings and the User.Read.All application permission (already consented).')
param entraAccountCheckEnabled bool = false

@description('The Teams bot (phase 8): the Azure Bot registration with the Teams channel, and the endpoint on the public app. Needs deployPublicApp. Off changes nothing else.')
param teamsBotEnabled bool = false
@allowed(['managedIdentity', 'clientSecret'])
@description('managedIdentity: this template makes a user-assigned identity, attaches it to the public app and the worker, and registers the bot as it (no secret). clientSecret: the bot is an Entra app registration made by hand (teamsBotAppId, and the secret teamsBotClientSecret).')
param teamsBotIdentity string = 'managedIdentity'
@description('The bot\'s Entra application (client) id. Only for teamsBotIdentity clientSecret; with a managed identity it is the identity\'s client id (output teamsBotAppId).')
param teamsBotAppId string = ''
@description('The directory whose users the bot serves. Empty uses the tenant of the subscription.')
param teamsBotTenantIdOverride string = ''

@description('Scheduled mailbox changes (forwarding, full access, Send As): the Automation account with its own identity and the fixed runbooks, the worker identity gets Automation Job Operator on it, and every app runs with MAILBOX_EXECUTOR=azure (the worker also gets the Automation settings). Off changes nothing else. The owner must also grant the account identity Exchange rights by hand (infra/README.md, "Mailbox changes: the Automation account").')
param mailboxAutomationEnabled bool = false
@description('The tenant initial domain, e.g. contoso.onmicrosoft.com: what the runbooks pass to Connect-ExchangeOnline -Organization. Required with mailboxAutomationEnabled.')
param mailboxTenantDomain string = ''

// ---- Secrets (supplied at deploy time, stored in Key Vault) -----------------

@secure()
param postgresAdminPassword string
@secure()
param sessionSecretKey string
@secure()
@description('Session key for the public app and worker, which never serve an agent session but whose settings check needs a non-default value. Generate it separately from SESSION_SECRET_KEY so the two rotate independently and reading this one forges nothing.')
param internalSessionSecretKey string
@secure()
param graphWebhookClientState string
@secure()
@description('Optional until Entra SSO is registered for this environment.')
param ssoClientSecret string = ''
@secure()
@description('Optional until Graph mail is set up (plan: phase 3).')
param graphClientSecret string = ''
@secure()
@description('Teams Workflows webhook URL for the support channel. Optional until Teams posts are switched on; only the worker can read it.')
param teamsNewTicketWebhookUrl string = ''
@secure()
@description('The Teams bot\'s client secret. Only for teamsBotIdentity clientSecret; the public app and the worker read it, no other app can.')
param teamsBotClientSecret string = ''

// ---- Names ------------------------------------------------------------------

var suffix = uniqueString(resourceGroup().id)
var envShort = take(environmentName, 4)
var tags = {
  app: 'ticketing'
  environment: environmentName
}
var dbName = 'ticketing'
var dbAdminLogin = 'ticketing_admin'
var storageContainerName = 'attachments'
var keyVaultName = 'kv-${prefix}-${envShort}-${take(suffix, 6)}'

// Apps exist only when there is an image to run.
var deployApps = !empty(image)

// One identity per app and for the migrate job, so a compromised app can use
// only what its own identity was granted (the public app faces the internet).
resource identityWeb 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${prefix}-${environmentName}-web'
  location: location
  tags: tags
}

resource identityPublic 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${prefix}-${environmentName}-public'
  location: location
  tags: tags
}

resource identityWorker 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${prefix}-${environmentName}-worker'
  location: location
  tags: tags
}

resource identityMigrate 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${prefix}-${environmentName}-migrate'
  location: location
  tags: tags
}

// The Teams bot's own identity (managedIdentity mode): it has no role and no secret access, it only lets the
// Azure Bot and the two apps that call the Bot Connector (public, worker) prove who the bot is.
var botUsesIdentity = teamsBotEnabled && teamsBotIdentity == 'managedIdentity'
resource identityBot 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = if (botUsesIdentity) {
  name: 'id-${prefix}-${environmentName}-bot'
  location: location
  tags: tags
}
var teamsBotTenantId = empty(teamsBotTenantIdOverride) ? subscription().tenantId : teamsBotTenantIdOverride
var botAppIdValue = botUsesIdentity ? identityBot!.properties.clientId : teamsBotAppId
var botIdentityIds = botUsesIdentity ? [identityBot!.id] : []

module network 'modules/network.bicep' = {
  name: 'network'
  params: {
    location: location
    tags: tags
    prefix: prefix
    environmentName: environmentName
  }
}

module monitoring 'modules/monitoring.bicep' = {
  name: 'monitoring'
  params: {
    location: location
    tags: tags
    prefix: prefix
    environmentName: environmentName
    retentionDays: logRetentionDays
    dailyCapGb: logDailyCapGb
    alertEmail: alertEmail
  }
}

module registry 'modules/registry.bicep' = {
  name: 'registry'
  params: {
    location: location
    tags: tags
    name: 'acr${prefix}${environmentName}${suffix}'
    assignRoles: assignRoles
    pullPrincipalIds: [
      identityWeb.properties.principalId
      identityPublic.properties.principalId
      identityWorker.properties.principalId
      identityMigrate.properties.principalId
    ]
  }
}

module postgres 'modules/postgres.bicep' = {
  name: 'postgres'
  params: {
    location: location
    tags: tags
    name: '${prefix}-${environmentName}-pg-${take(suffix, 4)}'
    databaseName: dbName
    adminLogin: dbAdminLogin
    adminPassword: postgresAdminPassword
    skuName: postgresSku
    skuTier: postgresTier
    storageSizeGb: postgresStorageGb
    backupRetentionDays: postgresBackupRetentionDays
    highAvailability: postgresHighAvailability
    delegatedSubnetId: network.outputs.postgresSubnetId
    privateDnsZoneId: network.outputs.postgresDnsZoneId
  }
}

module storage 'modules/storage.bicep' = {
  name: 'storage'
  params: {
    location: location
    tags: tags
    name: 'st${prefix}${envShort}${take(suffix, 6)}'
    skuName: storageSku
    containerName: storageContainerName
    coolAfterDays: attachmentsCoolAfterDays
    // Attachments are handled by the web app (uploads, viewing) and the worker
    // (mail ingestion). The public app and the migrate job never touch files.
    assignRoles: assignRoles
    accessPrincipalIds: [
      identityWeb.properties.principalId
      identityWorker.properties.principalId
    ]
    // Stored files are deleted by the web app during a request (data protection, ticket deletion) and by the worker
    // (blob-cleanup, the anonymisation purge), so both get the version-deleter role. Not the public app or the
    // migrate job.
    versionDeleterPrincipalIds: [
      identityWeb.properties.principalId
      identityWorker.properties.principalId
    ]
    versionDeleterRoleName: 'Ticketing blob version deleter (${environmentName})'
  }
}

module keyvault 'modules/keyvault.bicep' = {
  name: 'keyvault'
  params: {
    location: location
    tags: tags
    name: keyVaultName
    purgeProtection: purgeProtection
    assignRoles: assignRoles
    secretReaders: secretReaders
    databaseUrl: 'postgresql+psycopg2://${dbAdminLogin}:${uriComponent(postgresAdminPassword)}@${postgres.outputs.fqdn}:5432/${dbName}?sslmode=require'
    sessionSecretKey: sessionSecretKey
    internalSessionSecretKey: internalSessionSecretKey
    graphWebhookClientState: graphWebhookClientState
    ssoClientSecret: ssoClientSecret
    graphClientSecret: graphClientSecret
    teamsNewTicketWebhookUrl: teamsNewTicketWebhookUrl
    teamsBotClientSecret: teamsBotIdentity == 'clientSecret' ? teamsBotClientSecret : ''
  }
}

module appEnvironment 'modules/container-apps-environment.bicep' = {
  name: 'container-apps-environment'
  params: {
    location: location
    tags: tags
    name: 'cae-${prefix}-${environmentName}'
    subnetId: network.outputs.containerAppsSubnetId
    logAnalyticsWorkspaceName: monitoring.outputs.workspaceName
  }
}

module alerts 'modules/alerts.bicep' = {
  name: 'alerts'
  params: {
    tags: tags
    prefix: prefix
    environmentName: environmentName
    actionGroupId: monitoring.outputs.actionGroupId
    postgresServerId: postgres.outputs.id
  }
}

// Mailbox changes: the Automation account the worker asks to change Exchange. The worker's role on it is
// written here when assignRoles is on; the account's own Exchange rights are granted by hand.
module automation 'modules/automation.bicep' = if (mailboxAutomationEnabled) {
  name: 'automation'
  params: {
    location: location
    tags: tags
    name: 'aa-${prefix}-${environmentName}-mailbox'
    workerPrincipalId: identityWorker.properties.principalId
    assignRoles: assignRoles
  }
}

// ---- Apps -------------------------------------------------------------------

// Who may read which secret, and so which secrets each app receives. Container
// Apps read these from Key Vault with the app's own identity. Web holds the
// session key and the SSO secret; nothing else does. The migrate job gets the
// database URL only. The web app also gets the Graph secret and webhook state
// because agents send replies and the settings check wants them together.
var optionalSsoSecret = !empty(ssoClientSecret) ? ['sso-client-secret'] : []
var optionalGraphSecret = !empty(graphClientSecret) ? ['graph-client-secret'] : []
var webSecretNames = concat(
  ['database-url', 'session-secret-key', 'graph-webhook-client-state'],
  optionalSsoSecret,
  optionalGraphSecret
)
// Public receives the webhook and stores it (it checks the client state and writes to the database;
// it makes no Graph calls) and checks the emailed approval links with the internal key the worker
// signs them with. It holds no Graph secret: the worker is the only app that calls Graph with one
// besides web. The one exception is directory reads for the Teams bot (Log as ticket looks up an author
// who has never signed in): with the bot on, GRAPH_DIRECTORY_IDENTITY=managedIdentity makes the public
// app read the directory (nothing else) as its own user-assigned identity, which an Entra admin grants
// the Graph permission User.Read.All by hand (infra/README.md, "Directory reads for Log as ticket").
var publicBaseSecretNames = ['database-url', 'session-secret-key-internal', 'graph-webhook-client-state']
// The bot's secret goes to the two apps that call the Bot Connector: public (replies) and the worker (messages
// to people). Web and the migrate job never see it.
var optionalBotSecret = teamsBotEnabled && teamsBotIdentity == 'clientSecret' && !empty(teamsBotClientSecret) ? ['teams-bot-client-secret'] : []
var publicSecretNames = concat(publicBaseSecretNames, optionalBotSecret)
var optionalTeamsSecret = !empty(teamsNewTicketWebhookUrl) ? ['teams-new-ticket-webhook-url'] : []
// The worker is the only app that posts to Teams.
var workerSecretNames = concat(publicSecretNames, optionalGraphSecret, optionalTeamsSecret)
var migrateSecretNames = ['database-url']

// Handed to the key vault module, which grants each identity read access to
// exactly its listed secrets.
var secretReaders = [
  { principalId: identityWeb.properties.principalId, secrets: webSecretNames }
  { principalId: identityPublic.properties.principalId, secrets: publicSecretNames }
  { principalId: identityWorker.properties.principalId, secrets: workerSecretNames }
  { principalId: identityMigrate.properties.principalId, secrets: migrateSecretNames }
]

var secretEnvNames = {
  'database-url': 'DATABASE_URL'
  'session-secret-key': 'SESSION_SECRET_KEY'
  'session-secret-key-internal': 'SESSION_SECRET_KEY'
  'graph-webhook-client-state': 'GRAPH_WEBHOOK_CLIENT_STATE'
  'sso-client-secret': 'SSO_CLIENT_SECRET'
  'graph-client-secret': 'GRAPH_CLIENT_SECRET'
  'teams-new-ticket-webhook-url': 'TEAMS_NEW_TICKET_WEBHOOK_URL'
  'teams-bot-client-secret': 'TEAMS_BOT_CLIENT_SECRET'
}
var vaultSecretsUrl = 'https://${keyVaultName}${environment().suffixes.keyvaultDns}/secrets/'

var webSecrets = [for n in webSecretNames: { name: n, keyVaultUrl: '${vaultSecretsUrl}${n}', identity: identityWeb.id }]
var publicSecrets = [for n in publicSecretNames: { name: n, keyVaultUrl: '${vaultSecretsUrl}${n}', identity: identityPublic.id }]
var workerSecrets = [for n in workerSecretNames: { name: n, keyVaultUrl: '${vaultSecretsUrl}${n}', identity: identityWorker.id }]
var migrateSecrets = [for n in migrateSecretNames: { name: n, keyVaultUrl: '${vaultSecretsUrl}${n}', identity: identityMigrate.id }]

// database-url -> DATABASE_URL, session-secret-key -> SESSION_SECRET_KEY, ...
var webSecretEnv = [for n in webSecretNames: { name: secretEnvNames[n], secretRef: n }]
var publicSecretEnv = [for n in publicSecretNames: { name: secretEnvNames[n], secretRef: n }]
var workerSecretEnv = [for n in workerSecretNames: { name: secretEnvNames[n], secretRef: n }]
var migrateSecretEnv = [for n in migrateSecretNames: { name: secretEnvNames[n], secretRef: n }]

var webName = 'ca-${prefix}-${environmentName}-web'
var webBaseUrl = !empty(webAppBaseUrl) ? webAppBaseUrl : 'https://${webName}.${appEnvironment.outputs.defaultDomain}'
var publicName = 'ca-${prefix}-${environmentName}-public'
// Empty when there is no public app to point at, so an approval email waits (the app refuses to
// build a link without it) instead of going out with a link to a host that does not exist.
var publicAppUrl = deployPublicApp ? (!empty(publicAppBaseUrl) ? publicAppBaseUrl : 'https://${publicName}.${appEnvironment.outputs.defaultDomain}') : ''

// Addresses a workload profiles environment reserves for its own infrastructure,
// Envoy ingress included (learn.microsoft.com/azure/container-apps/custom-virtual-networks).
// No client can connect from them, so trusting them for X-Forwarded-For is safe.
var containerAppsPlatformRanges = [
  '100.100.0.0/17'
  '100.100.128.0/19'
  '100.100.160.0/19'
  '100.100.192.0/19'
]

var commonEnv = [
  { name: 'ENV', value: environmentName }
  // Migrations run in the migrate job, not at container start.
  { name: 'RUN_MIGRATIONS', value: 'false' }
  { name: 'UVICORN_WORKERS', value: string(uvicornWorkers) }
  // Trust X-Forwarded-* only from the ingress proxies. In a workload profiles
  // environment the Envoy ingress reaches the app from the platform's reserved
  // 100.100.x.x ranges, not from our subnet: trusting only the subnet made every
  // request look as if it came from 100.100.0.x (activity log, sessions, rate
  // limits). Without it the app also sees http and drops the HTTPS-only session
  // cookie. Not '*': then uvicorn takes the leftmost X-Forwarded-For entry, which
  // the client controls; with a list it takes the rightmost untrusted entry, the
  // address Envoy appended.
  { name: 'FORWARDED_ALLOW_IPS', value: join(concat([network.outputs.containerAppsSubnetPrefix], containerAppsPlatformRanges), ',') }
  { name: 'STORAGE_ACCOUNT_NAME', value: storage.outputs.name }
  { name: 'STORAGE_CONTAINER', value: storageContainerName }
  { name: 'APPLICATIONINSIGHTS_CONNECTION_STRING', value: monitoring.outputs.appInsightsConnectionString }
  { name: 'APPLICATIONINSIGHTS_SAMPLING_RATIO', value: appInsightsSamplingRatio }
  { name: 'SSO_TENANT_ID', value: ssoTenantId }
  { name: 'SSO_CLIENT_ID', value: ssoClientId }
  { name: 'GRAPH_TENANT_ID', value: graphTenantId }
  { name: 'GRAPH_CLIENT_ID', value: graphClientId }
  { name: 'GRAPH_SHARED_MAILBOX', value: graphSharedMailbox }
  { name: 'SUPER_ADMIN_EMAILS', value: superAdminEmails }
  // Every process that queues mail needs the mode (off queues nothing); the worker sends it.
  { name: 'MAIL_SENDING', value: mailSending }
  // Two addresses: the approval link in an email points at the public app, a Teams card's
  // "Open ticket" points at the web app.
  { name: 'PUBLIC_BASE_URL', value: publicAppUrl }
  { name: 'WEB_BASE_URL', value: webBaseUrl }
  { name: 'TEAMS_NEW_TICKET_ENABLED', value: toLower(string(teamsNewTicketEnabled)) }
  { name: 'TEAMS_NOTIFICATIONS_ENABLED', value: toLower(string(teamsNotificationsEnabled)) }
  // The bot's switch and ids reach every app (the settings check wants them together); only the public app
  // serves the endpoint, and only public and the worker hold the credential.
  { name: 'TEAMS_BOT_ENABLED', value: toLower(string(teamsBotEnabled)) }
  { name: 'TEAMS_BOT_APP_ID', value: teamsBotEnabled ? botAppIdValue : '' }
  { name: 'TEAMS_BOT_TENANT_ID', value: teamsBotEnabled ? teamsBotTenantId : '' }
]

// Directory reads for Log as ticket (#547): the public app only, and only with the bot on. No secret.
var directoryIdentityEnv = teamsBotEnabled ? [{ name: 'GRAPH_DIRECTORY_IDENTITY', value: 'managedIdentity' }] : []  // public app only

// Every process that can create a mailbox change must say which executor is in use, or it refuses (app/mailbox_executor.py);
// only the worker also gets the Automation settings, because only it calls Azure.
var mailboxExecutorEnv = mailboxAutomationEnabled ? [{ name: 'MAILBOX_EXECUTOR', value: 'azure' }] : []

var allowRules = [
  for (cidr, i) in webAllowedCidrs: {
    name: 'allow-${i}'
    description: 'Office or VPN range'
    ipAddressRange: cidr
    action: 'Allow'
  }
]

// Web: agents, login, admin. Restricted to office and VPN ranges.
module web 'modules/container-app.bicep' = if (deployApps) {
  name: 'app-web'
  params: {
    location: location
    tags: tags
    name: webName
    environmentId: appEnvironment.outputs.id
    identityId: identityWeb.id
    registryServer: registry.outputs.loginServer
    image: image
    secrets: webSecrets
    env: concat(commonEnv, webSecretEnv, [
      { name: 'APP_ROLE', value: 'web' }
      { name: 'AZURE_CLIENT_ID', value: identityWeb.properties.clientId }
      { name: 'SSO_REDIRECT_URI', value: '${webBaseUrl}/auth/callback' }
    ], mailboxExecutorEnv)
    ingress: {
      external: true
      targetPort: 8000
      allowInsecure: false
      transport: 'auto'
      ipSecurityRestrictions: allowRules
    }
    cpu: '0.5'
    memory: '1Gi'
    minReplicas: webMinReplicas
    maxReplicas: webMaxReplicas
    httpConcurrentRequests: 30
  }
  dependsOn: [
    keyvault
    postgres
  ]
}

// Public: Graph webhook, feedback and reopen links, Teams bot, /health.
// Same image, different routes (APP_ROLE=public). Open to the internet because
// Microsoft and end users off the VPN have to reach it. Kept warm because Graph
// expects an answer within 3 seconds and a cold start would miss it. It has no
// storage access and cannot read the web session key or the SSO secret.
module publicApp 'modules/container-app.bicep' = if (deployApps && deployPublicApp) {
  name: 'app-public'
  params: {
    location: location
    tags: tags
    name: publicName
    environmentId: appEnvironment.outputs.id
    identityId: identityPublic.id
    extraIdentityIds: botIdentityIds
    registryServer: registry.outputs.loginServer
    image: image
    secrets: publicSecrets
    env: concat(commonEnv, publicSecretEnv, [
      { name: 'APP_ROLE', value: 'public' }
      { name: 'AZURE_CLIENT_ID', value: identityPublic.properties.clientId }
    ], mailboxExecutorEnv, directoryIdentityEnv)
    ingress: {
      external: true
      targetPort: 8000
      allowInsecure: false
      transport: 'auto'
      ipSecurityRestrictions: []
    }
    cpu: '0.5'
    memory: '1Gi'
    minReplicas: 1
    maxReplicas: 2
    httpConcurrentRequests: 30
  }
  dependsOn: [
    keyvault
    postgres
  ]
}

// The Azure Bot: the Teams channel and the messaging endpoint on the public app. Only with the public app, since
// that is where the endpoint is; it needs no image, so it can be made before the first app deploy.
module teamsBot 'modules/teams-bot.bicep' = if (teamsBotEnabled && deployPublicApp) {
  name: 'teams-bot'
  params: {
    tags: tags
    name: 'bot-${prefix}-${environmentName}-${take(suffix, 6)}'
    publicAppUrl: publicAppUrl
    appId: botAppIdValue
    tenantId: teamsBotTenantId
    appType: botUsesIdentity ? 'UserAssignedMSI' : 'SingleTenant'
    identityResourceId: botUsesIdentity ? identityBot!.id : ''
  }
}

// Worker: scheduled jobs. No ingress, exactly one replica, otherwise every
// job runs once per replica.
module worker 'modules/container-app.bicep' = if (deployApps && deployWorker) {
  name: 'app-worker'
  params: {
    location: location
    tags: tags
    name: 'ca-${prefix}-${environmentName}-worker'
    environmentId: appEnvironment.outputs.id
    identityId: identityWorker.id
    extraIdentityIds: botIdentityIds
    registryServer: registry.outputs.loginServer
    image: image
    command: ['python', '-m', 'app.worker']
    secrets: workerSecrets
    env: concat(commonEnv, workerSecretEnv, [
      { name: 'APP_ROLE', value: 'worker' }
      { name: 'PRESENCE_ENABLED', value: toLower(string(presenceEnabled)) }
      { name: 'MAILBOX_TIME_ZONES_ENABLED', value: toLower(string(mailboxTimeZonesEnabled)) }
      { name: 'ENTRA_ACCOUNT_CHECK_ENABLED', value: toLower(string(entraAccountCheckEnabled)) }
      { name: 'GRAPH_SUBSCRIPTION_ENABLED', value: toLower(string(graphSubscriptionEnabled)) }
      // Where Microsoft delivers notifications: the public app (https only). Empty when there is none.
      { name: 'GRAPH_NOTIFICATION_URL', value: !empty(publicAppUrl) ? '${publicAppUrl}/webhooks/graph/notifications' : '' }
      { name: 'MAIL_CATCH_UP_ENABLED', value: toLower(string(mailCatchUpEnabled)) }
      { name: 'INBOUND_ENABLED', value: toLower(string(inboundEnabled)) }
      { name: 'AZURE_CLIENT_ID', value: identityWorker.properties.clientId }
    ], mailboxAutomationEnabled ? [
      // Scheduled mailbox changes go through the Automation account (app/mailbox_executor_azure.py).
      { name: 'MAILBOX_EXECUTOR', value: 'azure' }
      { name: 'MAILBOX_AUTOMATION_RESOURCE_ID', value: automation!.outputs.id }
      { name: 'MAILBOX_TENANT_DOMAIN', value: mailboxTenantDomain }
    ] : [])
    ingress: null
    cpu: '0.5'
    memory: '1Gi'
    minReplicas: 1
    maxReplicas: 1
  }
  dependsOn: [
    keyvault
    postgres
  ]
}

// Migrations: started by the deploy workflow before the apps move to the new
// image. Start it with: az containerapp job start -n <job> -g <rg>
module migrate 'modules/migrate-job.bicep' = if (deployApps) {
  name: 'job-migrate'
  params: {
    location: location
    tags: tags
    name: 'job-${prefix}-${environmentName}-migrate'
    environmentId: appEnvironment.outputs.id
    identityId: identityMigrate.id
    registryServer: registry.outputs.loginServer
    image: image
    secrets: migrateSecrets
    env: concat(commonEnv, migrateSecretEnv)
  }
  dependsOn: [
    keyvault
    postgres
  ]
}

output resourceGroupName string = resourceGroup().name
output registryLoginServer string = registry.outputs.loginServer
output registryName string = registry.outputs.name
output keyVaultName string = keyvault.outputs.name
output storageAccountName string = storage.outputs.name
output postgresServerName string = postgres.outputs.name
output containerAppsEnvironmentName string = appEnvironment.outputs.name
output webAppName string = webName
output migrateJobName string = 'job-${prefix}-${environmentName}-migrate'
output webUrl string = webBaseUrl
output publicAppName string = publicName
output publicUrl string = publicAppUrl
@description('The object id of the Automation account identity: grant it Exchange.ManageAsApp and an Exchange directory role by hand.')
output mailboxAutomationIdentityPrincipalId string = mailboxAutomationEnabled ? automation!.outputs.identityPrincipalId : ''
output mailboxAutomationName string = mailboxAutomationEnabled ? automation!.outputs.name : ''
output webIdentityClientId string = identityWeb.properties.clientId
@description('The Teams bot application id (also TEAMS_BOT_APP_ID): what the Teams app package is built with (teams-app/build_package.py).')
output teamsBotAppId string = teamsBotEnabled ? botAppIdValue : ''
output teamsBotMessagingEndpoint string = teamsBotEnabled && deployPublicApp ? '${publicAppUrl}/api/teams/messages' : ''
