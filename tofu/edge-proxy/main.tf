terraform {
  required_version = ">= 1.9"
  required_providers {
    cloudflare = {
      source  = "cloudflare/cloudflare"
      version = "5.30.0"
    }
    http = {
      source  = "hashicorp/http"
      version = "3.6.3"
    }
  }
}

variable "account_id" {
  type        = string
  description = "Cloudflare account that holds the Worker."
}

variable "zone_id" {
  type        = string
  description = "Zone that holds the routes."
}

variable "name" {
  type        = string
  description = "Name of the Worker."
}

variable "origins" {
  type        = map(string)
  description = "Public host => origin host, both lowercase."

  validation {
    # DNS allows 63 characters a label and 253 in all. A scheme, port, path or IP address does not match.
    condition = alltrue([
      for host in concat(keys(var.origins), values(var.origins)) :
      length(host) <= 253 && can(regex("^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$", host))
    ])
    error_message = "Each host and origin must be a plain lowercase hostname."
  }
}

variable "routes" {
  type        = map(string)
  description = "Routes managed here: pattern => Worker that answers it. To back out a move, set the old Worker's name again. No plan deletes a route while this module's call stays in place; removing or renaming the call does. To drop a pattern, delete its route in Cloudflare, then remove it here before the next apply."

  validation {
    condition     = alltrue([for pattern in keys(var.routes) : can(regex("^[^/:*?#]+/[^*?#]*\\*?$", pattern))])
    error_message = "Each pattern must be host/path, with no scheme and with * only at the end."
  }
  validation {
    condition     = alltrue([for pattern, script in var.routes : script != var.name || contains(keys(var.origins), split("/", pattern)[0])])
    error_message = "A pattern given to this Worker has a host that is not in origins, so the Worker would answer it with 404."
  }
}

variable "other_routes" {
  type        = map(string)
  description = "Every other route in the zone: pattern => owning Worker, or \"\" for a route that disables Workers. Compared, never changed."

  validation {
    condition     = length(setintersection(keys(var.other_routes), keys(var.routes))) == 0
    error_message = "A pattern is in both routes and other_routes."
  }
  validation {
    # A wildcard is probed at a filled-in address, which a longer pattern could win. An exact pattern is beaten only
    # by the same one with a scheme. Schemes and case are ignored, so a doubtful pair is refused.
    condition = alltrue(flatten([
      for probed, address in local.probe_addresses : [
        for other, bare in { for p in concat(keys(var.routes), keys(var.other_routes)) : p => lower(replace(p, "/^https?:\\/\\//", "")) } :
        other == probed || length(bare) < length(probed) || (!endswith(probed, "*") && endswith(bare, "*")) ||
        !(endswith(bare, "*") ? startswith(lower(address), trimsuffix(bare, "*")) : bare == lower(address))
      ]
    ]))
    error_message = "Another pattern would answer the probe of a route given to this Worker, so that probe would prove nothing."
  }
}

locals {
  declared = merge(var.other_routes, var.routes)

  # The one definition of the probe: sent below, answered by the Worker through its PROBE binding.
  probe = { header = "X-Edge-Probe", value = "edge-probe" }
  # An address that only the named pattern should win: a wildcard is filled in, so an exact route cannot answer for it.
  probe_addresses = tomap({ for pattern, script in var.routes : pattern => replace(pattern, "*", local.probe.value) if script == var.name })
}

resource "cloudflare_workers_script" "this" {
  account_id         = var.account_id
  script_name        = var.name
  main_module        = "worker.js"
  content_file       = "${path.module}/worker.js"
  content_sha256     = filesha256("${path.module}/worker.js")
  compatibility_date = "2026-06-01"
  bindings = [
    { name = "ORIGINS", type = "json", json = jsonencode(var.origins) },
    { name = "PROBE", type = "json", json = jsonencode(local.probe) },
  ]
}

# No workers.dev address: the Worker answers only on its routes.
resource "cloudflare_workers_script_subdomain" "this" {
  account_id       = var.account_id
  script_name      = cloudflare_workers_script.this.script_name
  enabled          = false
  previews_enabled = false
}

resource "cloudflare_workers_route" "this" {
  for_each = var.routes
  zone_id  = var.zone_id
  pattern  = each.key
  script   = each.value

  depends_on = [cloudflare_workers_script.this]

  lifecycle {
    # Without its route, a host's paths fall to whatever else serves the host.
    prevent_destroy = true
  }
}

# Read before any change, so a route nobody declared stops the plan: a more specific route takes traffic unseen.
data "cloudflare_workers_routes" "before" {
  zone_id = var.zone_id

  lifecycle {
    postcondition {
      condition = (
        jsonencode({ for r in self.result : r.pattern => r.script == null ? "" : r.script if !contains(keys(var.routes), r.pattern) })
        == jsonencode(var.other_routes)
      )
      error_message = "The zone's unmanaged routes are not exactly other_routes, each with its declared Worker."
    }
  }
}

# Read after a pending route change, or during the plan when there is none: the zone holds every declared route.
data "cloudflare_workers_routes" "after" {
  zone_id    = var.zone_id
  depends_on = [cloudflare_workers_route.this]

  lifecycle {
    postcondition {
      condition     = jsonencode({ for r in self.result : r.pattern => r.script == null ? "" : r.script }) == jsonencode(local.declared)
      error_message = "The zone's routes are not exactly routes and other_routes, each with its declared Worker."
    }
  }
}

# Asks through the public address, because a listed route can still be served by something else.
# Only routes given to this Worker are probed. A route handed back to another Worker is only compared above.
data "http" "probe" {
  for_each           = local.probe_addresses
  url                = "https://${each.value}"
  request_headers    = { (local.probe.header) = local.probe.value }
  request_timeout_ms = 10000
  depends_on         = [cloudflare_workers_route.this]

  retry {
    attempts     = 3
    min_delay_ms = 1000
  }

  lifecycle {
    postcondition {
      condition     = lookup(self.response_headers, local.probe.header, "") == local.probe.value
      error_message = "The Worker did not answer on this route. A route that moved seconds ago can still be spreading: plan again."
    }
  }
}
