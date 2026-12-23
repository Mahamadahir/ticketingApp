// PostgreSQL Flexible Server, private access only. Automated backups with
// point-in-time restore replace the old pg_dump-to-S3 plan.

param location string
param tags object
param name string
param databaseName string
param adminLogin string
@secure()
param adminPassword string
param skuName string
param skuTier string
param storageSizeGb int
param backupRetentionDays int
@allowed(['Disabled', 'ZoneRedundant'])
param highAvailability string
param delegatedSubnetId string
param privateDnsZoneId string

resource server 'Microsoft.DBforPostgreSQL/flexibleServers@2024-08-01' = {
  name: name
  location: location
  tags: tags
  sku: {
    name: skuName
    tier: skuTier
  }
  properties: {
    version: '16'
    administratorLogin: adminLogin
    administratorLoginPassword: adminPassword
    storage: {
      storageSizeGB: storageSizeGb
      autoGrow: 'Enabled'
    }
    backup: {
      backupRetentionDays: backupRetentionDays
      geoRedundantBackup: 'Disabled'
    }
    highAvailability: {
      mode: highAvailability
    }
    network: {
      delegatedSubnetResourceId: delegatedSubnetId
      privateDnsZoneArmResourceId: privateDnsZoneId
      // publicNetworkAccess is deliberately not set: a server in a delegated
      // subnet has no public endpoint, and setting it alongside VNet
      // integration may be rejected. Unverified (docs lookup failed); check on
      // the first what-if.
    }
    authConfig: {
      activeDirectoryAuth: 'Disabled'
      passwordAuth: 'Enabled'
    }
  }
}

// Extensions the migrations create must be allow-listed on Flexible Server first. pg_trgm backs the trigram
// indexes that ticket search uses for its ILIKE match (app/models.py, migration f3a9c2d7e481).
resource allowedExtensions 'Microsoft.DBforPostgreSQL/flexibleServers/configurations@2024-08-01' = {
  parent: server
  name: 'azure.extensions'
  properties: {
    value: 'PG_TRGM'
    source: 'user-override'
  }
}

resource database 'Microsoft.DBforPostgreSQL/flexibleServers/databases@2024-08-01' = {
  parent: server
  name: databaseName
  properties: {
    charset: 'UTF8'
    collation: 'en_US.utf8'
  }
}

output id string = server.id
output name string = server.name
output fqdn string = server.properties.fullyQualifiedDomainName
